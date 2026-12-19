/* Web UIと閲覧専用ZIPで、同じ翻訳データを表示時に適用する。 */
const mdrTranslations = globalThis.markupDiffMessages
  ?? JSON.parse(document.querySelector("[data-i18n]")?.textContent || "{}");

/** messageを翻訳し、valuesに対応する名前付きプレースホルダーを置換する。 */
function _(message, values) {
  const translated = Object.hasOwn(mdrTranslations, message) ? mdrTranslations[message] : message;
  if (!values) return translated;
  return translated.replace(/%%|%\(([a-zA-Z_][a-zA-Z_0-9]*)\)[sd]/g, (match, name) => (
    name === undefined ? "%" : String(values[name] ?? match)
  ));
}
