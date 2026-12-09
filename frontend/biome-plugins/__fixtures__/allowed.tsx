declare function t(key: string): string;
declare function cn(...args: string[]): string;
declare const x: string;
declare const items: string[];
function Foo() {
  return null;
}

export function Allowed() {
  return (
    <div className="flex" data-testid="x" aria-label={t("a")}>
      {t("x")}
      <span> · </span>
      {" "}
      {x === "active" && <Foo />}
      <span className={cn("flex")} />
      <span>{items.join(", ")}</span>
      <span>{"-"}</span>
      <span>{x === "a" ? t("p") : t("q")}</span>
      <input placeholder={t("s")} title={x === "a" ? t("p") : t("q")} />
      <span>{`${x}`}</span>
      <span>{`${x} · ${items.length}`}</span>
      <input title={`${x}-${items.length}`} />
      <input placeholder={x === "a" ? `${x}` : `${items.length}`} />
    </div>
  );
}
