# Runbook: rotate `OPENRAG_ENCRYPTION_KEY` for an OpenRAG backend (any tenant namespace)

Rotates the backend encryption key of one OpenRAG tenant deployment on Kubernetes, using the Python CLI [`rotate_encryption_key.py`](rotate_encryption_key.py) (`check`, `apply-to-copy`, `verify`) on an isolated copy of the data. Expect about 15 minutes of backend downtime.

The runbook only needs the tenant namespace. It discovers the deployment, the data volume, the key secret, the data and config paths, and the tenant id from the cluster.

**Scope**

- Covers: SQLite (`openrag.db`) deployments where the data directory is on a PVC mounted into the backend, with `connections.json`, OAuth token caches, and an optional `config/config.yaml`.
- Does not cover: PostgreSQL (`DATABASE_URL` set; step 1 stops), `LANGFLOW_SECRET_KEY` and Langflow data (a separate key; keep it unchanged), OpenSearch.
- Operator-managed deployments: if the backend Deployment is owned by an `OpenRAG` custom resource, the Operator rejects in-place key changes and will report `OPENRAG_ENCRYPTION_KEY value mismatch`. It may also rebuild the key secret from its own state and undo step 10. Use this runbook on an Operator-managed instance only in a development environment, with the owners' agreement. For production, follow [the reference procedure](../../docs/docs/reference/rotate-encryption-key.mdx): run a new instance with new key material and the verified data.

**Rules**

- Keys only ever go in through a hidden prompt, a pipe, or stdin. Never put a key in a command argument or in shell history, and never print one.
- Stop on any error or unexpected count. Never retry on a copy where `apply-to-copy` failed; start again from step 7.
- Use `rotate_encryption_key.py` from the same OpenRAG version as the deployment, or newer. The files in this folder were tested on image `release-saas-0.8.1`.
- Commands work in bash and zsh. Do not use `read -p`; zsh treats `-p` as "coprocess" and the key is silently not read.
- You need on your workstation: `kubectl` with permission to scale the Deployment, create pods, and patch the key secret in the tenant namespace; `python3`; and a checkout of this folder.

## 0. Set up your terminal

Run this in every new terminal. The only value you provide is the tenant namespace.

```bash
export NS=<tenant-namespace>
export STAMP=$(date +%F)
export TOOLS=$(umask 077; mktemp -d)        # private scratch dir on your workstation
```

Create the discovery helper. It is read-only and has three modes:

```bash
cat > $TOOLS/discover.py <<'DISCOVER_PY'
import json, os, shlex, sys

KEY_SETTINGS = {"OPENRAG_DATA_PATH", "OPENRAG_CONFIG_PATH", "OPENRAG_TENANT_ID",
                "OPENRAG_ENCRYPTION_KEY", "DATABASE_URL"}


def emit(values):
    for k, v in values.items():
        print(f"export {k}={shlex.quote(str(v))}")


def read_env():
    """Parse the .env on stdin the way the backend's python-dotenv does for simple lines."""
    dot = {}
    keylines = 0
    for line in sys.stdin:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            dot[k] = v.strip().strip('"').strip("'")
            keylines += k == "OPENRAG_ENCRYPTION_KEY"
    if keylines != 1:
        sys.exit("STOP: expected exactly one OPENRAG_ENCRYPTION_KEY line in .env, found %d" % keylines)
    return dot


def analyse(path):
    items = json.load(open(path))["items"]
    if len(items) != 1:
        sys.exit("STOP: expected exactly one backend deployment, found %d" % len(items))
    d = items[0]
    spec = d["spec"]["template"]["spec"]
    c = next((x for x in spec["containers"] if x["name"] == "backend"), None)
    if c is None:
        sys.exit("STOP: no container named 'backend'")
    vols = {v["name"]: v for v in spec.get("volumes", [])}
    mounts = c.get("volumeMounts", [])
    pvc = [m for m in mounts if "persistentVolumeClaim" in vols.get(m["name"], {})]
    env = [m for m in mounts if "secret" in vols.get(m["name"], {})
           and m["mountPath"].endswith("/.env") and m.get("subPath")]
    if len(pvc) != 1 or len(env) != 1:
        sys.exit("STOP: expected one PVC mount and one secret-backed .env mount on the backend container")
    return d, spec, c, vols, pvc[0], env[0]


mode = sys.argv[1]
if mode == "deploy":
    d, spec, c, vols, pvc, env = analyse(sys.argv[2])
    clash = sorted({e["name"] for e in c.get("env", [])} & KEY_SETTINGS)
    if clash:
        sys.exit("STOP: set in the Deployment env, not only in .env: " + ", ".join(clash))
    if c.get("envFrom"):
        print("WARNING: envFrom is set; make sure it does not override the .env settings", file=sys.stderr)
    emit({
        "DEP": d["metadata"]["name"],
        "REPLICAS": d["spec"]["replicas"],
        "IMG": c["image"],
        "PVC": vols[pvc["name"]]["persistentVolumeClaim"]["claimName"],
        "ENV_SECRET": vols[env["name"]]["secret"]["secretName"],
        "ENV_KEY": env["subPath"],
        "SEL": ",".join(f"{k}={v}" for k, v in d["spec"]["selector"]["matchLabels"].items()),
        "OWNER": ",".join(o["kind"] for o in d["metadata"].get("ownerReferences", [])) or "none",
    })
elif mode == "paths":                      # .env arrives on stdin; argv[2] = container working dir
    dot = read_env()
    if dot.get("DATABASE_URL"):
        sys.exit("STOP: DATABASE_URL is set (PostgreSQL); this runbook covers SQLite only")

    def path(key, default):
        p = dot.get(key) or default
        return os.path.normpath(p if os.path.isabs(p) else os.path.join(sys.argv[2], p))

    emit({"DATA": path("OPENRAG_DATA_PATH", "data"),
          "CFG": path("OPENRAG_CONFIG_PATH", "config"),
          "TENANT": dot.get("OPENRAG_TENANT_ID") or "openrag"})
elif mode == "key":                        # .env on stdin; writes the parsed key to stdout, for piping only
    sys.stdout.write(read_env()["OPENRAG_ENCRYPTION_KEY"] + "\n")
elif mode == "helper":                     # argv: dep.json, helper pod name
    d, spec, c, vols, pvc, env = analyse(sys.argv[2])
    pod = {
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": sys.argv[3]},
        "spec": {
            "restartPolicy": "Never",
            "securityContext": spec.get("securityContext", {}),
            "containers": [{
                "name": "tools", "image": c["image"], "command": ["sleep", "7200"],
                "securityContext": c.get("securityContext", {}),
                "resources": {"requests": {"cpu": "250m", "memory": "512Mi"},
                              "limits": {"cpu": "1", "memory": "1Gi"}},
                "volumeMounts": [{"name": "data", "mountPath": pvc["mountPath"]},
                                 {"name": "tmp", "mountPath": "/tmp"}],
            }],
            "volumes": [
                {"name": "data", "persistentVolumeClaim":
                    {"claimName": vols[pvc["name"]]["persistentVolumeClaim"]["claimName"]}},
                {"name": "tmp", "emptyDir": {}},
            ],
        },
    }
    for k in ("serviceAccountName", "imagePullSecrets", "tolerations", "nodeSelector",
              "affinity", "priorityClassName"):
        if k in spec:
            pod["spec"][k] = spec[k]
    print(json.dumps(pod))
else:
    sys.exit("usage: discover.py deploy|paths|key|helper ...")
DISCOVER_PY
```

## 1. Preflight (backend still running)

```bash
kubectl -n $NS get deploy -l app.kubernetes.io/component=be -o json > $TOOLS/dep.json
python3 $TOOLS/discover.py deploy $TOOLS/dep.json > $TOOLS/dep.env && . $TOOLS/dep.env
export H=${DEP}-rotation                 # helper pod name
P=$(kubectl -n $NS get pod -l "$SEL" -o name | head -1); echo "backend pod: $P"
[ -n "$P" ] || echo "STOP: no running backend pod; preflight needs the backend running (step 4 stops it)"
WORKDIR=$(kubectl -n $NS exec $P -c backend -- pwd)
kubectl -n $NS get secret $ENV_SECRET -o go-template='{{index .data "'"$ENV_KEY"'"}}' | base64 -d \
  | python3 $TOOLS/discover.py paths "$WORKDIR" > $TOOLS/paths.env && . $TOOLS/paths.env
echo "deployment=$DEP replicas=$REPLICAS image=$IMG"
echo "volume claim=$PVC  key secret=$ENV_SECRET ($ENV_KEY)  owner=$OWNER"
echo "data dir=$DATA  config dir=$CFG  tenant=$TENANT"
```

- If any command prints `STOP:`, do not continue. Typical causes: more than one backend Deployment, PostgreSQL in use, or a setting that lives in the Deployment `env` instead of the `.env` secret.
- If no Deployment is found, check the label: the backend Deployment of an Operator-managed tenant carries `app.kubernetes.io/component=be`. Use `kubectl -n $NS get deploy --show-labels` and adjust the `-l` selector.
- Write down `REPLICAS`. You restore it in step 11.
- If `OWNER` is `OpenRAG`, read the Operator note under **Scope** first.
- The data inventory runs in step 5, once the helper pod exists.

## 2. Back up the existing (old) encryption key in IBM Secrets Manager

Navigate to IBM Secrets Manager and find the OpenRAG encryption key secret that corresponds to the tenant namespace, for example:

```
<c-WORKLOAD-ID>-openrag-encryption-key
```

Confirm the secret value matches the key the backend actually uses, in the `.env` of `$ENV_SECRET` (and the corresponding Kubernetes secret in the tenant namespace, if it has a different name). Compare fingerprints (first 12 hex characters of a SHA-256) so no key is displayed. Compute the Secrets Manager one on your workstation by piping the value into `shasum -a 256 | cut -c1-12`, and the cluster one with:

```bash
kubectl -n $NS get secret $ENV_SECRET -o go-template='{{index .data "'"$ENV_KEY"'"}}' | base64 -d \
  | python3 $TOOLS/discover.py key | tr -d '\n' | shasum -a 256 | cut -c1-12
```

The two must match.

DO NOT PROCEED BEYOND THIS POINT if you cannot find the secret in IBM Secrets Manager, or if the fingerprints differ.

## 3. Get the keys

1. **New key.** Generate a Base64 key for 32 bytes in a private terminal and store it in your secrets manager before you cut over:
   ```bash
   openssl rand -base64 32
   ```
2. **Old key.** It is the key the backend uses now, in the `.env` of `$ENV_SECRET`. Store it in your secrets manager too. Step 7 pipes it into the helper without printing it, so you do not need to type it.

Do not copy a key from the Operator's key secret, if there is one. It can differ from the key the pod actually uses.

## 4. Stop the backend

```bash
kubectl -n $NS scale deploy/$DEP --replicas=0
kubectl -n $NS wait --for=delete pod -l "$SEL" --timeout=180s
kubectl -n $NS get deploy $DEP        # 0/0; check again after a minute that it stays at 0
```

If something scales it back up, stop and pause that controller with its owners. The data volume is single-attach, so the helper cannot start while the backend runs.

## 5. Start the helper pod

The helper runs the backend image with the backend's own security context, node placement, and service account, plus the data volume and an empty `/tmp`. Nothing else is mounted.

```bash
python3 $TOOLS/discover.py helper $TOOLS/dep.json $H | kubectl -n $NS create -f -
kubectl -n $NS wait --for=condition=Ready pod/$H --timeout=240s
hx() { kubectl -n $NS exec -i $H -c tools -- "$@"; }
hx python3 -c "import cryptography, sqlalchemy, aiosqlite, yaml; print('python deps ok')"
```

The image has no `tar`, so the commands below use Python. Copy the migration scripts and the file helper into the helper pod. Run this from the `scripts/migration/` folder of your checkout:

```bash
tar -cf - rotate_encryption_key.py rotation_paths.py \
  | hx python3 -c 'import sys,tarfile,os;os.makedirs("/tmp/migration",exist_ok=True);tarfile.open(fileobj=sys.stdin.buffer,mode="r|").extractall("/tmp/migration")'
hx sh -c 'cat > /tmp/rot.py' <<'ROT_PY'
"""Inventory, backup, work-copy, promote and restore helper for the key-rotation runbook.

Environment: DATA (data dir), CFG (config dir), optional WORK (default /tmp/work).
Usage: rot.py inventory | tar | copy DEST | workcopy | promote | restore DIR
"""
import glob, json, os, shutil, sqlite3, sys, tarfile

DATA, CFG = os.environ["DATA"], os.environ["CFG"]
WORK = os.environ.get("WORK", "/tmp/work")
PATTERNS = ("google_drive_*.json", "onedrive_*.json", "sharepoint_*.json",
            "conversations.json", "session_ownership.json")


def die(msg):
    sys.exit("STOP: " + msg)


def files():
    names = ["connections.json"] if os.path.isfile(os.path.join(DATA, "connections.json")) else []
    for pat in PATTERNS:
        names += sorted(os.path.basename(p) for p in glob.glob(os.path.join(DATA, pat))
                        if not p.endswith(".backup"))
    return names


def config_rel():
    rel = os.path.relpath(CFG, DATA)
    if rel == ".":
        die("config dir equals data dir - unsupported layout")
    if rel.startswith(".."):
        if os.path.exists(os.path.join(CFG, "config.yaml")):
            die("config.yaml is outside the data volume - ask the owner")
        return None
    return rel if os.path.isdir(CFG) else None


def require_offline_db():
    if not os.path.isfile(os.path.join(DATA, "openrag.db")):
        die("openrag.db not found in the data dir")
    for s in ("-wal", "-shm", "-journal"):
        if os.path.exists(os.path.join(DATA, "openrag.db" + s)):
            die("SQLite sidecar present: openrag.db" + s)


def snapshot_db(dest):
    src = sqlite3.connect("file:" + os.path.join(DATA, "openrag.db") + "?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    src.backup(dst)
    dst.close()
    src.close()


def inventory():
    require_offline_db()
    print("data dir:", DATA, "| config dir:", CFG, "| config present:", config_rel())
    for n in ["openrag.db"] + files():
        print(f"  {n}  {os.path.getsize(os.path.join(DATA, n))} bytes")
    conn = os.path.join(DATA, "connections.json")
    if not os.path.isfile(conn):
        # The backend creates the file on its first saved connection; absent means none.
        print("connections: 0 (no connections.json - no connector has been saved yet)")
        return
    try:
        doc = json.load(open(conn))
    except ValueError:
        die("connections.json is empty or not valid JSON - restore it from a backup")
    if isinstance(doc, dict) and "ciphertext" in doc:
        print("connections: file is encrypted as a whole; step 8 'check' reports its contents")
        return
    recs = doc.get("connections", []) if isinstance(doc, dict) else doc
    if not isinstance(recs, list):
        die("connections.json: expected a list of connection records")
    print("connections:", len(recs))
    if not recs:
        print("WARNING: connections.json lists no connections - restore it before rotating if that is unexpected")
    for r in recs:
        cfg = r.get("config") if isinstance(r, dict) else None
        tf = cfg.get("token_file") if isinstance(cfg, dict) else None
        if not tf:
            continue
        where = "ok" if os.path.isfile(tf) else "MISSING (counts as 'absent OAuth cache paths')"
        inside = os.path.abspath(tf).startswith(os.path.abspath(DATA) + os.sep)
        print(f"  token_file {tf}: {where}{'' if inside else '  <-- outside the data dir: needs --map-token-cache'}")


def tar_out():
    require_offline_db()
    names = ["openrag.db"] + files() + ([config_rel()] if config_rel() else [])
    os.chdir(DATA)
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as t:
        for n in names:
            t.add(n)
    print("\n".join(names), file=sys.stderr)


def copy(dest):
    require_offline_db()
    dest = os.path.join(DATA, dest)
    if os.path.exists(dest):
        die(dest + " already exists (an earlier attempt?). Keep it if it predates any promote and skip this step; otherwise pass a new name and use that name in step 13")
    os.makedirs(dest, mode=0o700)
    for n in files():
        shutil.copy2(os.path.join(DATA, n), dest)
    if config_rel():
        shutil.copytree(CFG, os.path.join(dest, "config"))
    snapshot_db(os.path.join(dest, "openrag.db"))
    for f in sorted(os.listdir(dest)):
        print(f, os.path.getsize(os.path.join(dest, f)))


def workcopy():
    require_offline_db()
    shutil.rmtree(WORK, ignore_errors=True)
    for sub in ("data", "config", "keys"):
        os.makedirs(os.path.join(WORK, sub), mode=0o700)
    os.chmod(WORK, 0o700)
    snapshot_db(os.path.join(WORK, "data", "openrag.db"))
    for n in files():
        shutil.copy2(os.path.join(DATA, n), os.path.join(WORK, "data"))
    if config_rel():
        shutil.copytree(CFG, os.path.join(WORK, "config"), dirs_exist_ok=True)
    for r, _, fs in os.walk(WORK):
        for f in sorted(fs):
            print(os.path.join(r, f), os.path.getsize(os.path.join(r, f)))


def put_back(src_dir, label):
    for f in sorted(os.listdir(src_dir)):
        if f == "config":
            continue
        tmp = os.path.join(DATA, ".new." + f)
        shutil.copy2(os.path.join(src_dir, f), tmp)
        os.replace(tmp, os.path.join(DATA, f))
        print(label, f)


def promote():
    put_back(os.path.join(WORK, "data"), "promoted")
    cfg = os.path.join(WORK, "config", "config.yaml")
    if os.path.isfile(cfg):
        tmp = os.path.join(CFG, ".new.yaml")
        shutil.copy2(cfg, tmp)
        os.replace(tmp, os.path.join(CFG, "config.yaml"))
        print("promoted config.yaml")


def set_aside(path):
    os.replace(path, path + ".rolled-back")
    print("set aside", os.path.basename(path), "->", os.path.basename(path) + ".rolled-back")


def restore(src):
    src = os.path.join(DATA, src)
    if not os.path.isfile(os.path.join(src, "openrag.db")):
        die("no openrag.db in " + src)
    # Files the backup does not have were written after it (new key or a crashed
    # backend's SQLite sidecars); leaving them would mix them with the old data.
    kept = set(os.listdir(src))
    for n in [n for n in files() if n not in kept] + ["openrag.db" + s for s in ("-wal", "-shm", "-journal")]:
        if os.path.exists(os.path.join(DATA, n)):
            set_aside(os.path.join(DATA, n))
    put_back(src, "restored")
    cfg = os.path.join(src, "config", "config.yaml")
    if os.path.isfile(cfg):
        tmp = os.path.join(CFG, ".new.yaml")
        shutil.copy2(cfg, tmp)
        os.replace(tmp, os.path.join(CFG, "config.yaml"))
        print("restored config.yaml")
    elif os.path.isfile(os.path.join(CFG, "config.yaml")):
        set_aside(os.path.join(CFG, "config.yaml"))


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "inventory":
    inventory()
elif cmd == "tar":
    tar_out()
elif cmd == "copy" and len(sys.argv) == 3:
    copy(sys.argv[2])
elif cmd == "workcopy":
    workcopy()
elif cmd == "promote":
    promote()
elif cmd == "restore" and len(sys.argv) == 3:
    restore(sys.argv[2])
else:
    sys.exit(__doc__)
ROT_PY
rot() { hx env DATA="$DATA" CFG="$CFG" WORK=/tmp/work python3 /tmp/rot.py "$@"; }
rot inventory
```

Read the `inventory` output:

- `connections: 0 (no connections.json ...)` is normal when no connector (Google Drive, OneDrive, SharePoint, IBM credentials) was ever saved: the backend creates the file on the first save. If you expected connections, stop and restore the file from a backup first.
- Otherwise `connections.json` must list the connections you expect. If it lists none unexpectedly, stop and restore it from a backup first.
- Every `token_file` should say `ok`. A `MISSING` entry only adds one to the `absent OAuth cache paths` count; that connection needs re-authorizing in the UI later, and it does not block the rotation.
- A token path marked `outside the data dir` needs `--map-token-cache STORED_PATH COPY_PATH` in step 8. Stage the file under `/tmp/work/data` first. Ask the owner if you meet this.
- A `STOP:` line (SQLite sidecars, `config.yaml` outside the volume) must be resolved before you go on.

Define `hx` and `rot` again in every new terminal (the two function lines above).

## 6. Back up (rollback set)

**6.1 Snapshot the volume.** Take a snapshot of the PVC `$PVC` with your usual tooling, now that writers are stopped.

**6.2 Copy the files to your workstation.** `kubectl exec` can drop the end of a binary stream and still exit 0, so the tar is built inside the helper first and the download is retried until its checksum matches. Run from a private directory:

```bash
mkdir -p ~/openrag-rotation-$NS-$STAMP && chmod 700 ~/openrag-rotation-$NS-$STAMP && cd ~/openrag-rotation-$NS-$STAMP
rm -f pre-rotation.tar
hx env DATA="$DATA" CFG="$CFG" sh -c 'python3 /tmp/rot.py tar > /tmp/pre-rotation.tar'
SUM=$(hx sha256sum /tmp/pre-rotation.tar | cut -d' ' -f1); echo "pod checksum: $SUM"
OK=no
for i in 1 2 3 4 5; do
  hx cat /tmp/pre-rotation.tar > pre-rotation.tar
  if [ "$(shasum -a 256 pre-rotation.tar | cut -d' ' -f1)" = "$SUM" ]; then OK=yes; echo "download ok on try $i"; break; fi
  echo "try $i: checksum mismatch, retrying"
done
[ "$OK" = yes ] && tar -tvf pre-rotation.tar || echo "STOP: download incomplete after 5 tries"
```

Go on to step 6.3 only when the output shows all of these:

- `download ok on try N` (any `N` from 1 to 5). `try N: checksum mismatch, retrying` lines before it are fine.
- A `tar -tvf` listing with no `tar:` error lines, such as `Truncated input file`.
- In that listing: `openrag.db` with the same size as in step 5's inventory, every OAuth cache from the inventory, and `connections.json` if the inventory found one.

If the output ends with `STOP: download incomplete after 5 tries`, or any of the above is missing, stop and do not go on. Store the tar with the old key.

**6.3 Make an on-volume copy** (SQLite backup API for the database; refuses to overwrite):

```bash
rot copy pre-rotation-$STAMP
```

The sizes must match step 5's inventory. This copy is your fast rollback source in step 13.

## 7. Make the isolated working copy and load the keys

```bash
rot workcopy
```

- `connections.json` must be present and non-empty if the inventory listed connections, and every OAuth cache must be present.
- If `config.yaml` exists it is copied and rotated too (`config.yaml providers` appears in the counts).
- If an OAuth cache has another name or location, add `--token-cache <path relative to /tmp/work/data>` to all three commands in step 8.

**Old key.** It comes straight from the secret, so you never type or see it. `discover.py key` parses `.env` like the backend does (quotes and `\r` removed):

```bash
kubectl -n $NS get secret $ENV_SECRET -o go-template='{{index .data "'"$ENV_KEY"'"}}' | base64 -d \
  | python3 $TOOLS/discover.py key | hx sh -c 'umask 077; cat > /tmp/work/keys/old'
```

**New key.** Paste it at the hidden prompt:

```bash
printf 'NEW key: ' >&2; IFS= read -rs K; echo >&2
printf '%s\n' "$K" | hx sh -c 'umask 077; cat > /tmp/work/keys/new'; unset K
```

**Check the key files without printing them:**

```bash
hx sh -c 'for f in old new; do printf "%s: %s bytes, %s lines, hash %s\n" $f $(wc -c < /tmp/work/keys/$f) $(wc -l < /tmp/work/keys/$f) $(tr -d "\n" < /tmp/work/keys/$f | sha256sum | cut -c1-12); done; ls -l /tmp/work/keys'
```

- `new` must show `45 bytes, 1 lines` (44 Base64 characters plus the newline). Any other size means the key is not Base64 for 32 bytes.
- `old` must be 1 line and more than 1 byte.
- The two hashes must differ. Both files must be mode `-rw-------`.

## 8. Check, rotate, verify (on the copy)

The block runs the three tools, then prints one `NEXT:` line that tells you where to go. If `verify` reports `No ciphertext found`, it also checks the copy for encrypted values the tools might have missed. That check is read-only and prints counts and file names only.

```bash
L=$TOOLS/step7.log
hx env DATA="$DATA" CFG="$CFG" TENANT="$TENANT" sh -c '
set -e
W=/tmp/work; M=/tmp/migration
C="--data-dir $W/data --config-dir $W/config --sqlite $W/data/openrag.db --source-data-dir $DATA --tenant-id $TENANT"
echo "### 1 check (old key, read-only)"; python3 $M/rotate_encryption_key.py check $C --old-key-file $W/keys/old --new-key-file $W/keys/new
echo "### 2 apply-to-copy";              python3 $M/rotate_encryption_key.py apply-to-copy $C --original-data-dir "$DATA" --original-config-dir "$CFG" --old-key-file $W/keys/old --new-key-file $W/keys/new
echo "### 3 verify (new key only)";      env -u OPENRAG_ENCRYPTION_KEY python3 $M/rotate_encryption_key.py verify $C --key-file $W/keys/new
' 2>&1 | tee "$L"
if grep -q '^verify succeeded' "$L" && ! grep -q 'No ciphertext found' "$L"; then
  echo 'NEXT: rotation passed. Compare the counts against the pass criteria below, then go to "Promote the rotated files".'
elif grep -q '^check succeeded' "$L" && grep -q '^apply-to-copy succeeded' "$L" && grep -q '^verify failed: No ciphertext found' "$L"; then
  echo "### 4 look for encrypted values the tools did not find"
  hx python3 - <<'PY'
import os, sqlite3
c = sqlite3.connect("file:/tmp/work/data/openrag.db?mode=ro", uri=True)
tabs = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
fields = {"users": ["email", "display_name"],
          "user_preferences": ["agent_system_prompt_override", "provider_overrides", "preferences_json"],
          "workspace_config": ["value"],
          "snapshot_sources": ["access_key_enc", "secret_key_enc"]}
found = 0
for t, cols in fields.items():
    if t not in tabs:
        print(t, "table missing")
        continue
    n = c.execute(f"select count(*) from {t}").fetchone()[0]
    for col in cols:
        nn = c.execute(f"select count(*) from {t} where {col} is not null and {col} != ''").fetchone()[0]
        env = c.execute(f"select count(*) from {t} where {col} like '%ciphertext%'").fetchone()[0]
        found += env
        print(f"{t}.{col}: rows={n} non-empty={nn} with-ciphertext={env}")
files = [os.path.join(r, f) for r, _, fs in os.walk("/tmp/work") if "/keys" not in r for f in fs if f != "openrag.db"]
enc = sorted(p for p in files if "ciphertext" in open(p, errors="ignore").read())
print("files with ciphertext in the copy:", enc or "none")
if found or enc:
    print("NEXT: STOP. Encrypted data or files exist that were not rotated. Do not promote or switch the key; delete the helper pod and scale the backend back to 1.")
else:
    print('NEXT: nothing is encrypted. Skip "Promote the rotated files". Go to "Switch the backend to the new key", then "Restart and smoke test".')
PY
else
  echo 'NEXT: STOP. A tool failed. Read the output and see "If it fails" below.'
fi
```

**Where to go, by the last `NEXT:` line**

- `NEXT: rotation passed.` Check the pass criteria below, then go to **Promote the rotated files**.
- `NEXT: nothing is encrypted.` The tools found no encrypted value, so `apply-to-copy` changed nothing and `verify` had nothing to test the new key against. This happens on a tenant where nobody has signed in yet and no provider key, OAuth secret, or connector was saved while a key was set. Skip **Promote the rotated files**; the copy is identical to the original, and its `verify` would fail the same way. Go straight to **Switch the backend to the new key**, then **Restart and smoke test**. Keep the old key until the smoke test passes. If the restarted backend logs decrypt errors, put the old key back with `put_key` and restart.
- `NEXT: STOP.` Do not promote or switch the key. If encrypted data was found that the tools did not rotate, delete the helper pod and scale the backend back to `1`; nothing has changed yet. If a tool failed, see **If it fails**.

If you do not need the new key now, you can stop after any outcome the same way: delete the helper pod and scale the backend back to `1`.

**Pass criteria** (for `NEXT: rotation passed.`)

- All three commands print `succeeded`.
- The counts in `check` and `verify` are identical. Compare them with what you expect: users, workspace settings, OAuth caches (plus `absent OAuth cache paths` for any missing cache), and connector secrets.

**If it fails**

- `unreadable encryption envelope`: the old key is wrong, or part of the data is already on a different key. Stop and find out which before doing anything else.
- `tenant mismatch`: the tenant id is wrong. It comes from `OPENRAG_TENANT_ID` in `.env`, otherwise `openrag`.
- Any `apply-to-copy` failure: discard the copy and repeat step 7 (`rot workcopy`, then reload both keys).

## 9. Promote the rotated files

The backend stays stopped. Each file is staged under a temporary name and then renamed over the original. Skip this section if **Check, rotate, verify** printed `NEXT: nothing is encrypted.`

```bash
rot promote
hx ls -l --time-style=full-iso "$DATA"
```

- The owner and mode must match what the files had before (compare with the inventory and the backup).
- There must be no `openrag.db-wal`, `-shm`, or `-journal` files.

Verify the real files, using only the new key:

```bash
hx env DATA="$DATA" CFG="$CFG" TENANT="$TENANT" sh -c '
CD=$CFG; [ -d "$CD" ] || CD=/tmp/work/config
env -u OPENRAG_ENCRYPTION_KEY python3 /tmp/migration/rotate_encryption_key.py verify --data-dir "$DATA" --config-dir "$CD" --sqlite "$DATA/openrag.db" --source-data-dir "$DATA" --tenant-id "$TENANT" --key-file /tmp/work/keys/new'
```

The counts must match step 8.

## 10. Switch the backend to the new key

The backend reads the key from the `.env` entry of `$ENV_SECRET`. Define the function once; it takes the key on stdin, rewrites only the `OPENRAG_ENCRYPTION_KEY` line, and never prints it. Pass `--dry-run=server` as an argument to test without changing anything:

```bash
put_key() {
  local D; D=$(umask 077; mktemp -d) || return 1
  kubectl -n $NS get secret $ENV_SECRET -o go-template='{{index .data "'"$ENV_KEY"'"}}' | base64 -d > "$D/env"
  cat > "$D/patch.py" <<'PATCH_PY'
import base64, json, sys
env_file, secret_key = sys.argv[1], sys.argv[2]
new = sys.stdin.read().strip()
lines = open(env_file).read().splitlines()
hits = [i for i, l in enumerate(lines) if l.startswith("OPENRAG_ENCRYPTION_KEY=")]
if len(hits) != 1 or not new or "\n" in new:
    sys.exit("ERROR: expected exactly one OPENRAG_ENCRYPTION_KEY line and one non-empty key")
lines[hits[0]] = "OPENRAG_ENCRYPTION_KEY=" + new
print(json.dumps({"data": {secret_key: base64.b64encode(("\n".join(lines) + "\n").encode()).decode()}}))
PATCH_PY
  python3 "$D/patch.py" "$D/env" "$ENV_KEY" > "$D/patch.json" || { rm -rf "$D"; return 1; }
  kubectl -n $NS patch secret $ENV_SECRET --type merge --patch-file "$D/patch.json" "$@"
  local rc=$?; rm -rf "$D"; return $rc
}
```

Test it, then apply it:

```bash
hx cat /tmp/work/keys/new | put_key --dry-run=server     # prints "secret/<name> patched (server dry run)"
hx cat /tmp/work/keys/new | put_key                      # applies the change
```

Check that the secret now holds the new key. The two hashes must match:

```bash
kubectl -n $NS get secret $ENV_SECRET -o go-template='{{index .data "'"$ENV_KEY"'"}}' | base64 -d | grep '^OPENRAG_ENCRYPTION_KEY=' | cut -d= -f2- | tr -d '\n' | shasum -a 256 | cut -c1-12
hx sh -c "tr -d '\n' < /tmp/work/keys/new | sha256sum | cut -c1-12"
```

If the Operator reverts this patch on its next reconcile, the backend would restart on the old key and the rotated data would be unreadable. See the note under **Scope**.

## 11. Restart and smoke test

```bash
kubectl -n $NS delete pod $H                 # releases the volume and wipes /tmp/work, including the key files
kubectl -n $NS scale deploy/$DEP --replicas=1
kubectl -n $NS rollout status deploy/$DEP --timeout=300s
P=$(kubectl -n $NS get pod -l "$SEL" -o name | head -1)
kubectl -n $NS logs $P -c backend --tail=5000 | grep -iE 'Failed to decrypt|unreadable|Cannot decrypt|Skipping stored connection' || echo "no decrypt errors"
kubectl -n $NS logs $P -c backend --tail=5000 | grep 'Loaded persisted connector connections'
```

The `loaded_count` must equal the number of connections from the step 5 inventory (`0` when it found no `connections.json`). If the log shows `Skipping connection loading in no-auth mode` instead, the backend runs without auth and does not load connections. Then check in the UI:

- Sign in and open your profile and preferences.
- Run a chat with a model that uses a stored provider key.
- Sync an existing connector, or refresh its token.
- Confirm `connections.json` still lists your connections (skip if the deployment had none).

## 12. Rotate the IBM Secrets Manager secret for the OpenRAG encryption key

Run this only after step 11 passed, so the secret that the Operator and IBM Secrets Manager hold matches the key the backend now uses. Otherwise the Operator can reconcile the old key back, and the rotated data becomes unreadable.

1. Scale down (replicas = 0) the `intermediate-openrag-operator` deployment in the `openrag-control` namespace:

   ```bash
   kubectl scale deployment -n openrag-control intermediate-openrag-operator --replicas=0
   kubectl get deployment -n openrag-control intermediate-openrag-operator
   ```

   Make sure the deployment is scaled down (Ready `0/0`).

2. Navigate to IBM Secrets Manager and find the OpenRAG encryption key secret for the tenant namespace:

   ```
   <c-WORKLOAD-ID>-openrag-encryption-key
   ```

   **Rotate** the secret value to the new key (stored in step 3). Rotate it as a new version, so the old version stays retrievable until the rollback window closes. Make sure the stored value matches the new key exactly (no trailing spaces or newlines, if you enter it manually).

3. Delete the Kubernetes secret `c-WORKLOADID-openrag-encryption-key` in the tenant namespace:

   ```bash
   kubectl -n $NS delete secret <REPLACE WITH c-WORKLOADID-openrag-encryption-key secret name>
   ```

   The delete waits on the secret's `finalizers`. In a separate terminal, edit the secret and remove the `finalizers`:

   ```bash
   kubectl -n $NS edit secret <REPLACE WITH c-WORKLOADID-openrag-encryption-key secret name>
   ```

4. Scale up (replicas = 1) the `intermediate-openrag-operator` deployment:

   ```bash
   kubectl scale deployment -n openrag-control intermediate-openrag-operator --replicas=1
   kubectl get deployment -n openrag-control intermediate-openrag-operator
   ```

5. The `c-WORKLOADID-openrag-encryption-key` secret should be recreated. Check that it holds the new key without printing it. Each hash must match the new-key hash from step 7 (`hx sh -c "tr -d '\n' < /tmp/work/keys/new | sha256sum | cut -c1-12"`, or compute it from your secrets manager copy of the new key). If the helper pod is already deleted, compare with the hash of the `OPENRAG_ENCRYPTION_KEY` in `$ENV_SECRET` from the check at the end of step 10:

   ```bash
   kubectl -n $NS get secret <REPLACE WITH c-WORKLOADID-openrag-encryption-key secret name> \
     -o go-template='{{range $k,$v := .data}}{{$k}}{{"\n"}}{{end}}'      # data key names only
   kubectl -n $NS get secret <REPLACE WITH c-WORKLOADID-openrag-encryption-key secret name> \
     -o go-template='{{range $k,$v := .data}}{{$v}}{{end}}' | base64 -d | tr -d '\n' | shasum -a 256 | cut -c1-12
   ```

   The second command assumes the secret has one data key. If it has more, select the key with `{{index .data "<key>"}}`.

6. Restart the backend so it picks up the secret, and repeat the smoke test from step 11:

   ```bash
   kubectl -n $NS rollout restart deploy/$DEP
   kubectl -n $NS rollout status deploy/$DEP --timeout=300s
   ```

7. Confirm the backend pod becomes ready and the logs show no new decrypt errors (the `grep` in step 11).

If you must roll back after this step, also set the IBM Secrets Manager secret back to the old key version and recreate `c-WORKLOADID-openrag-encryption-key` from it, using the same scale-down, delete, and scale-up sequence, before you put the old key back in step 13.

## 13. Rollback

If any check fails:

1. Stop the backend: `kubectl -n $NS scale deploy/$DEP --replicas=0`, and wait for the pod to go (step 4).
2. Start a helper pod (step 5: only the pod creation and the `rot.py` copy are needed) and define `hx` and `rot`.
3. Restore the data as a unit: `rot restore pre-rotation-$STAMP`. Files the backup does not contain (a `connections.json` or OAuth cache created after the cutover, a `config.yaml` that did not exist before, SQLite `-wal`/`-shm`/`-journal` files) are renamed to `<name>.rolled-back`, because they hold new-key or post-backup data. If you lost the on-volume copy, restore from the step 6.2 tar or the PVC snapshot.
4. Put the old key back with the step 10 function. Take it from your secrets manager and paste it at a hidden prompt, never on the command line:
   ```bash
   printf 'OLD key: ' >&2; IFS= read -rs K; echo >&2
   printf '%s\n' "$K" | put_key; unset K
   ```
5. Delete the helper, scale the backend back to `$REPLICAS`, and repeat the smoke test.

Never run old data with the new key, or rotated data with the old key. Keep the old key and the backups until your rollback window closes.

## 14. Cleanup

- Delete the helper pod if it still exists: `kubectl -n $NS delete pod $H --ignore-not-found`. This also wipes `/tmp/work` with both key files.
- On your workstation: `rm -rf "$TOOLS"`, and move `pre-rotation.tar` into controlled storage together with the old key.
- On the volume: keep `pre-rotation-$STAMP/` until the rollback window closes, then delete it. Exclude `pre-rotation-*` directories from volume backups. Delete any plaintext key files left on the volume by earlier attempts, for example a `.openrag-keys/` directory, once both keys are in your secrets manager.
- Re-authorize any connection whose OAuth cache was missing (`absent OAuth cache paths` in the counts).
