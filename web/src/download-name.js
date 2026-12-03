// The names files are downloaded under. The server decides (Content-Disposition); this mirrors it for a single image.

export const ZIP_MAX_ITEMS = 2000;

// "chip.png" → "chip_new.png"; no extension (or an odd one) → "_new" at the end.
export function downloadName(name) {
  const dot = name.lastIndexOf('.');
  const stem = name.slice(0, dot), ext = name.slice(dot + 1);
  if (dot > 0 && ext && ext.length <= 10) return `${stem}_new.${ext}`;
  return name + '_new';
}
