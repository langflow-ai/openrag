# Rotate Langflow Fernet Key (IBM Cloud / OpenRag SaaS), without printing the key

Same procedure as [langflow-key-rotation.md](langflow-key-rotation.md), changed so that neither the old nor the new Fernet key is ever printed, typed into a command, or left in shell history. Keys travel only through files with mode 600, pipes, and command substitution. Fingerprints (the first 12 hex characters of a SHA-256) replace visual comparison.

The Langflow 'Fernet' key encrypts secrets in the Langflow sqlite database: global variables of type 'Credential', Langflow API keys (`apikey`), MCP server headers and environment values (`mcp_server`), MCP project auth settings (`folder`), deployment provider keys, Store API keys and SSO client secrets. `migrate_secret_key.py` re-encrypts all of them. After Fernet key-rotation, any Langflow Flows that use encrypted credentials should continue to work.

**Rules**

- Never run `cat`, `echo`, or `printenv` on a key, and never paste a key into a command. Do not enable `set -x`.
- The key files live in the fixed directory `/tmp/lf-key-rotation`. Every pod-shell step below starts by setting `K=/tmp/lf-key-rotation`, so you can exit and re-enter the pod shell between steps. The files survive as long as the pod is not restarted or recreated. If the pod restarts before step 7 finishes, the new key file is lost: start again from step 2.
- `migrate_secret_key.py` takes keys only as `--old-key` and `--new-key` arguments, and prints the new key in one line of its output. The commands below hide that line with `grep -v`. While the script runs, the keys are visible in the pod's process list to anyone who can run `ps` in that container.

## 1. Back-up the existing (old) Fernet key in IBM Secrets Manager

Navigate to IBM Secret Manager and find the OpenRag fernet key secret that corresponds to the OpenRag customer's tenant namespace:

```
<c-WORKLOAD-ID>-langflow-fernet-key
```

Confirm the secret value matches the value in the Kubernetes secret in the correspoding OpenRag tenant namespace (NOTE the slight difference in naming):

```
<c-WORKLOAD-ID>-openrag-fernet-key
```

DO NOT PROCEED BEYOND THIS POINT - If you cannot find the secret in IBM Secrets Manager.

## 2. Extract the actual (old) Fernet key on the Langflow pod, without printing it

Shell into the Langflow pod, create a private scratch directory, and write the old key into it:

```
K=/tmp/lf-key-rotation
(umask 077; mkdir "$K") || echo "STOP: $K already exists; see step 9 to remove it first"
grep '^LANGFLOW_SECRET_KEY=' /app/.env | cut -d= -f2- | tr -d '\n' > $K/old
ls -l $K/old
tr -d '\n' < $K/old | sha256sum | cut -c1-12
```

The file must be mode `-rw-------` and not empty. Compare the fingerprint with the one for the Secrets Manager copy, computed on your workstation without displaying the key (pipe the secret value into `shasum -a 256 | cut -c1-12`). The two must match. If they differ, stop.

## 3. Generate the new Fernet key into a file

In the pod shell:

```
K=/tmp/lf-key-rotation
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode(), end="")' > $K/new
chmod 600 $K/new
tr -d '\n' < $K/new | sha256sum | cut -c1-12
```

The two fingerprints (old and new) must differ.

Store the new key in IBM Secrets Manager now, before you migrate: the new key must exist outside the pod before the data depends on it. On your workstation, pipe it straight from the pod into your Secrets Manager tooling, for example:

```
kubectl -n <TENANT_NAMESPACE> exec <OPENRAG_LF_POD_NAME> -- cat /tmp/lf-key-rotation/new | <your secrets manager command that reads the value from stdin>
```

Store it as a new version of the secret in step 1, or as a pending version if your policy requires it.

## 4. Copy the migrate_secret_key.py script onto the Langflow pod

On your workstation:

First clone the git repository:
```
https://github.com/langflow-ai/openrag
```

then set your current working directory to
```
cd scripts/migration/langflow
```

then:
```
kubectl cp migrate_secret_key.py <REPLACE_WITH_OPENRAG_LF_POD_NAME>:/app/langflow-data/migrate_secret_key.py
```

## 5. Back up the Langflow database

Step 7 rewrites encrypted values in place. The old key alone cannot undo a partial or incorrect migration, so take a consistent copy of the database first. Do not proceed to step 6 until the backup is verified.

### 5.1 Install the `sqlite3` command on the pod (if it is missing)

The Langflow image has no `sqlite3` command, and the container user cannot install packages, so `microdnf install` alone does not work. Instead, download the RPM into a cache directory under `/tmp` and extract the one binary from it. The image has no `cpio` tool, so a short Python script unpacks the archive.

In the pod shell. First check that the pod is x86_64 (the commands below fetch the matching package), and whether `sqlite3` already exists:

```
uname -m
command -v sqlite3 || echo "sqlite3 not installed"
```

If `sqlite3` is already installed, use it in place of `/tmp/sqlite3` below and skip the rest of this section. Otherwise:

```
mkdir -p /tmp/yum-cache
microdnf --setopt=cachedir=/tmp/yum-cache install -y sqlite
```

The install itself may fail because the user is not root. That is fine: all you need is the downloaded RPM. Check that it is there, then extract the binary:

```
RPM=$(find /tmp/yum-cache -name 'sqlite-3*.rpm' | head -n 1)
echo "$RPM"
rpm2cpio "$RPM" > /tmp/sqlite.cpio

python3 - <<'PY'
import os

with open("/tmp/sqlite.cpio", "rb") as f:
    while True:
        header = f.read(110)
        if len(header) != 110:
            break
        if header[:6] not in (b"070701", b"070702"):
            raise ValueError("Unsupported CPIO format")

        size = int(header[54:62], 16)
        namesize = int(header[94:102], 16)

        name = f.read(namesize).rstrip(b"\0").decode()
        f.read(-(110 + namesize) % 4)
        if name == "TRAILER!!!":
            break

        data = f.read(size)
        f.read(-size % 4)

        if name.lstrip("./") == "usr/bin/sqlite3":
            with open("/tmp/sqlite3", "wb") as out:
                out.write(data)
            os.chmod("/tmp/sqlite3", 0o755)
            break

if not os.path.isfile("/tmp/sqlite3"):
    raise RuntimeError("sqlite3 executable not found")
PY

/tmp/sqlite3 --version
rm -rf /tmp/yum-cache /tmp/sqlite.cpio
```

`/tmp/sqlite3` is lost if the pod restarts. Repeat this section if you need it again (for example for a rollback after a restart).

### 5.2 Take the backup

In the pod shell. `.backup` uses the SQLite online backup API, which is safe while Langflow is running (a plain `cp` of a live SQLite file is not). The backup is written to the same persistent volume as the database, because `/tmp` is lost if the pod restarts. It is created with mode 600 because it contains the encrypted secrets:

```
B=/app/data/langflow.db.pre-rotation
[ -e "$B" ] && echo "STOP: $B already exists; move or remove it first"

(umask 077; /tmp/sqlite3 /app/data/langflow.db ".backup '$B'")

ls -l $B
/tmp/sqlite3 $B "PRAGMA integrity_check;"
sha256sum $B | cut -c1-12
```

The file must be mode `-rw-------`, not empty, and `integrity_check` must print `ok`. Record the fingerprint.

Also copy the backup off the pod, so that it survives the loss of the pod or the volume. On your workstation:

```
kubectl -n <TENANT_NAMESPACE> cp <OPENRAG_LF_POD_NAME>:/app/data/langflow.db.pre-rotation ./langflow.db.pre-rotation
chmod 600 ./langflow.db.pre-rotation
shasum -a 256 ./langflow.db.pre-rotation | cut -c1-12
```

The fingerprint must match the one recorded on the pod. If your environment takes volume snapshots, you can also take one now. Store the workstation copy (or your snapshot) according to your policy for data that contains encrypted credentials, and note where it is. This backup is encrypted with the **old** key, so it is only usable together with the old key from step 1.

## 6. Execute a Dry-Run of the Langflow DB migration

In the pod shell. The keys are read from the files and the line that echoes the new key is removed from the output:

```
K=/tmp/lf-key-rotation
cd /app/langflow-data

uv run python migrate_secret_key.py \
  --dry-run \
  --database-url sqlite:////app/data/langflow.db \
  --old-key "$(cat $K/old)" \
  --new-key "$(cat $K/new)" 2>&1 | grep -v 'provided new key'
```

Check that the output reports `Failed: 0` for every step and ends with `DRY RUN COMPLETE`.

## 7. Execute the real Langflow DB migration (with data encrypted with the new key)

In the pod shell:

```
K=/tmp/lf-key-rotation
cd /app/langflow-data

uv run python migrate_secret_key.py \
  --database-url sqlite:////app/data/langflow.db \
  --old-key "$(cat $K/old)" \
  --new-key "$(cat $K/new)" 2>&1 | grep -v 'provided new key'
```

The output must end with `MIGRATION COMPLETE` and `0 failures`. Because of the `grep` pipe, an exit code is not reliable; read the output.

The script also writes the new key to `secret_key` and the old key to `secret_key.backup.*` in its config directory (shown on the `Config dir:` line), both mode 600. Keep this key backup and the database backup from step 5 until the rollback window closes, and delete them afterwards (see "Clean up after the rollback window").

If the output reports any failure, or does not end with `MIGRATION COMPLETE`, do not continue. Follow "Rollback" below, starting with stage A.

## 8. Update the Kubernetes Secret (openrag-lf-env) with the updated (new) Fernet key

Run the following on your local bash shell. The new key is read from the pod straight into the environment of the `awk` process. It never appears in a command line or on screen:

```
NAMESPACE='<<REPLACE_WITH_OPENRAG_TENANT_NAMESPACE>>'
SECRET_NAME='openrag-lf-env'
LF_POD='<<REPLACE_WITH_OPENRAG_LF_POD_NAME>>'
K_PATH='/tmp/lf-key-rotation'

kubectl get secret "$SECRET_NAME" -n "$NAMESPACE" \
  -o jsonpath='{.data.\.env}' \
  | base64 -d \
  | NEW_SECRET_KEY="$(kubectl -n "$NAMESPACE" exec "$LF_POD" -- cat "$K_PATH/new")" \
    awk '/^LANGFLOW_SECRET_KEY=/ {print "LANGFLOW_SECRET_KEY=" ENVIRON["NEW_SECRET_KEY"]; next} {print}' \
  | jq -Rs '{stringData: {".env": .}}' \
  | kubectl patch secret "$SECRET_NAME" \
      -n "$NAMESPACE" \
      --type=merge \
      --patch-file=/dev/stdin
```

Check that the secret now holds the new key. The two fingerprints must match:

```
kubectl get secret "$SECRET_NAME" -n "$NAMESPACE" -o jsonpath='{.data.\.env}' | base64 -d \
  | grep '^LANGFLOW_SECRET_KEY=' | cut -d= -f2- | tr -d '\n' | shasum -a 256 | cut -c1-12
kubectl -n "$NAMESPACE" exec "$LF_POD" -- sh -c "tr -d '\n' < $K_PATH/new | sha256sum | cut -c1-12"
```

## 9. Delete the key files on the pod

In the pod shell:

```
K=/tmp/lf-key-rotation
rm -rf "$K"
unset K
```

## 10. Restart the Langflow pod

```
kubectl rollout restart deployment openrag-lf
```

Open a flow that uses a `Credential` variable and run it. Users must log in again.

## 11. Rotate the IBM Secrets Manager secret for the Langflow Fernet key

1. Scale down (replicas = 0) the intermediate-openrag-operator deployment in the openrag-control namespace
```
kubectl scale deployment -n openrag-control intermediate-openrag-operator --replicas=0
kubectl get deployment -n openrag-control intermediate-openrag-operator 
```
Ensure the deployment is scaled down , Ready status 0/0.

2. Navigate to IBM Secret Manager and find the OpenRag fernet key secret that corresponds to the OpenRag customer's tenant namespace:

```
<c-WORKLOAD-ID>-langflow-fernet-key
```

**Rotate** the IBM secret value to the new Fernet key value (stored in step 3).

Ensure the value stored in IBM Secrets Manager matches exactly (no trailing spaces or newlines - if entered manually) with the new fernet key value.

3. Delete the Kubernetes secret `c-WORKLOADID-openrag-fernet-key` (in the corresponding OpenRag tenant namespace)

```
kubectl delete secret <<REPLACE WITH c-WORKLOADID-openrag-fernet-key secret name>>
```
In a separate termainal shell, edit the secret and remove the `finalizers`:

```
kubectl edit secret <<REPLACE WITH c-WORKLOADID-openrag-fernet-key secret name>>
```

4. Scale up (replicas = 1) the intermediate-openrag-operator deployment in the openrag-control namespace
   
```
kubectl scale deployment -n openrag-control intermediate-openrag-operator --replicas=1
kubectl get deployment -n openrag-control intermediate-openrag-operator 
```

5. The  `c-xxxxx-openrag-fernet-key>` secret should be recreated
Check the decoded value of the secret, it should match the new secret from step 3) exactly.
```
alias gets='kubectl get secret -o go-template='\''{{range $k,$v := .data}}{{"### "}}{{$k}}{{"\n"}}{{$v|base64decode}}{{"\n\n"}}{{end}}'\'

gets <<REPLACE WITH c-WORKLOADID-openrag-fernet-key secret name>>
```

6. Perform a rollout restart of the Langflow deployment
```
kubectl rollout restart deployment openrag-lf
```

7. Double check that the Langflow pod comes up and becomes ready.  Also check the Langflow logs for any new errors about not being able to decrypt content
   
# Rollback if necessary

## Recovery: rotation done with the earlier script

Before this fix, `migrate_secret_key.py` only re-encrypted Credential variables, folder auth settings, Store API keys and SSO secrets. It left `apikey.api_key` and the secrets in `mcp_server.config` under the old key and still reported `0 failures`. Langflow then logs, for example whenever OpenRAG reads its MCP servers:

```
Decryption using UTF-8 encoded API key failed. Error: InvalidToken(). Retrying decryption using the raw string input.
API key decryption failed after retry. This may indicate a corrupted key or SECRET_KEY mismatch. Primary error: InvalidToken(), Secondary error: InvalidToken()
```

To finish such a rotation, run steps 2 to 7 again with these changes, and skip step 8 (the Secret already holds the new key):

- Step 2: write the **old** key (the previous version in Secrets Manager, or the `secret_key.backup.*` file the earlier run wrote) to `$K/old`.
- Step 3: write the **current** key (the one in `openrag-lf-env`) to `$K/new` instead of generating one.

Values already under the new key are left as they are, so the run re-encrypts only the values the earlier run skipped. The dry run must report `Failed: 0` for every step. A value Langflow rewrote after the earlier rotation holds whatever was written then; restore it from the database backup if it is wrong.

## Rollback

Never run data encrypted with one key against the other key: the key in `openrag-lf-env` and the contents of `langflow.db` must always be restored together. What has to be reverted depends on how far the procedure got. Find your stage, and do that stage and every stage before it that applies (stage C includes B, which includes A).

**Before you start**

- Do not delete or overwrite the old key version in IBM Secrets Manager (step 1) until the rollback window closes. Rotating the secret in step 11 must create a new version, so that the old one stays retrievable.
- Restoring the database backup discards everything Langflow wrote after step 5: flows, variables and users created or changed since then. Tell the tenant before you restore.
- Locate the database backup from step 5: `/app/data/langflow.db.pre-rotation` on the pod, or the copy on your workstation. If the pod or its volume is gone, copy the workstation file back with `kubectl cp` first, and check its fingerprint against the one you recorded.

### Stage A. The migration (step 6 or 7) failed, and step 8 was not run

`openrag-lf-env` still holds the old key, so only the database needs restoring (and only if step 7 started, because step 6 is a dry run and changes nothing).

In the pod shell, restore the backup into the live database with the SQLite backup API (do not overwrite the file with `cp`: Langflow has it open). If `/tmp/sqlite3` is gone because the pod restarted, repeat step 5.1 first:

```
/tmp/sqlite3 /app/data/langflow.db ".restore '/app/data/langflow.db.pre-rotation'"
/tmp/sqlite3 /app/data/langflow.db "PRAGMA integrity_check;"
```

The check must print `ok`. If the restore reports `database is locked`, or the pod cannot be reached, restore from your volume snapshot instead.

Then remove the key files (step 9), restart Langflow (step 10), and go to "Verify the rollback". `secret_key` in the script's config directory was changed by step 7. Langflow reads the key from `openrag-lf-env`, but if you keep that file, replace its content with the matching `secret_key.backup.*` file.

### Stage B. Step 8 or step 10 was run, and step 11 was not started

`openrag-lf-env` holds the new key. Restore the old key into it from the Secrets Manager backup (step 1), with the same piped method as step 8. On your workstation, the old key is read from your Secrets Manager tooling straight into the environment of the `awk` process:

```
NAMESPACE='<<REPLACE_WITH_OPENRAG_TENANT_NAMESPACE>>'
SECRET_NAME='openrag-lf-env'

kubectl get secret "$SECRET_NAME" -n "$NAMESPACE" \
  -o jsonpath='{.data.\.env}' \
  | base64 -d \
  | OLD_SECRET_KEY="$(<your secrets manager command that prints the old key version>)" \
    awk '/^LANGFLOW_SECRET_KEY=/ {print "LANGFLOW_SECRET_KEY=" ENVIRON["OLD_SECRET_KEY"]; next} {print}' \
  | jq -Rs '{stringData: {".env": .}}' \
  | kubectl patch secret "$SECRET_NAME" \
      -n "$NAMESPACE" \
      --type=merge \
      --patch-file=/dev/stdin
```

Check that the fingerprint of the key in the secret matches the fingerprint of the old key from step 2 (use the check at the end of step 8, with the old fingerprint). Then restore the database as in stage A, and restart Langflow (step 10) so that it picks up the old key. Do the database restore and the restart **after** the key is restored, so that Langflow never runs the old data against the new key, or the reverse.

### Stage C. Step 11 was started or completed

The new key may now also be in IBM Secrets Manager and in the operator-managed secret `c-WORKLOADID-openrag-fernet-key`. If you leave them, the operator can overwrite `openrag-lf-env` with the new key again. Revert them as well:

1. Scale down the `intermediate-openrag-operator` deployment, as in step 11.1.
2. In IBM Secrets Manager, set the `<c-WORKLOAD-ID>-langflow-fernet-key` secret back to the old key version. Confirm the value has no trailing spaces or newlines, and check its fingerprint against the old fingerprint from step 2.
3. Delete the `c-WORKLOADID-openrag-fernet-key` Kubernetes secret and remove its `finalizers`, as in step 11.3.
4. Scale up the `intermediate-openrag-operator` deployment and wait for it to recreate the secret, as in step 11.4 and 11.5. The decoded value must be the **old** key.
5. Do stage B (key in `openrag-lf-env`, database restore, restart).

### Verify the rollback

- The fingerprint of the key in `openrag-lf-env`, in `c-WORKLOADID-openrag-fernet-key` and in IBM Secrets Manager must all match the old key fingerprint from step 2.
- The Langflow pod becomes ready. The Langflow logs show no `InvalidToken` or `API key decryption failed` errors. Run a flow that uses a `Credential` variable, and check that OpenRAG can read its MCP servers. Users must log in again.
- If you restored the database, check that the flows and variables you expect from before step 5 are present.

Once the system is stable, write down why the rotation failed before you try again. To retry, delete the old `$K` files and the backup file from step 5 (or move them aside, because step 5 refuses to overwrite it) and start again from step 2.

### Clean up after the rollback window

When the rollback window has closed and Langflow runs normally on the new key, delete the database backups and the old-key backup:

```
rm -f /app/data/langflow.db.pre-rotation /tmp/sqlite3
rm -f <CONFIG_DIR>/secret_key.backup.*
```

Run the commands in the pod shell. `<CONFIG_DIR>` is the directory on the `Config dir:` line of the step 7 output. Also delete the workstation copy of the database backup (and the volume snapshot, if you took one) according to your retention policy.
