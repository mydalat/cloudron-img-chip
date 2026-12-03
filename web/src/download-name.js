// The names files are downloaded under. The server decides (Content-Disposition); this mirrors it for a single image.

export const ZIP_MAX_ITEMS = 2000;

// "chip.png" → "chip_new.png"; no extension (or one over 10 characters) → "_new" at the end. Characters are code points,
// as Python's len() counts them on the server; the cases both sides test are in tests/download-name-cases.json.
export function downloadName(name) {
  const dot = name.lastIndexOf('.');
  const stem = name.slice(0, dot), ext = name.slice(dot + 1);
  if (dot > 0 && ext && [...ext].length <= 10) return `${stem}_new.${ext}`;
  return name + '_new';
}

// The text a hidden download frame shows when the server answers with an error page instead of the file.
export function zipErrorMessage(text) {
  try {
    const message = JSON.parse(text)?.message;
    if (typeof message === 'string' && message) return message;
  } catch { /* not JSON */ }
  return 'Không tải được tệp ZIP, thử lại.';
}
