function Field(_props: { label: string }) {
  return null;
}
declare const ok: boolean;
declare const err: boolean;

export function Flagged() {
  return (
    <div>
      <p>Settings</p>
      <input placeholder="Search documents" />
      <button type="button" title="Close" />
      <Field label="Name" />
      <a href="/" aria-label="Open" />
      <img alt="Logo" src="/logo.png" />
      <p>{"World"}</p>
      <p>{ok ? "Yes" : "No"}</p>
      <p>{err && "Failed"}</p>
      <Field label={"Lbl"} />
      <button type="button" title={ok ? "A" : "B"} />
      <input placeholder={`Search`} />
      <p>{`Items: ${ok}`}</p>
    </div>
  );
}
