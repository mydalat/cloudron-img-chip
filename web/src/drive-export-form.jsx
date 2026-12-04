import { useEffect, useState } from 'react';
import { request } from './api.js';
import { SharedDrivePicker } from './shared-drive-picker.jsx';

// «Lên Drive»: where the chosen files (or whole folders) go. With default folders set on the server the main button
// sends there at once (each type to its own folder, names read from Drive now); the Shared Drive browser below picks
// another folder instead. Without defaults a folder must be picked.
export function DriveExportForm({ count, kinds, folders, max, hasDefaults, onSend, onCancel }) {
  const [defaults, setDefaults] = useState(hasDefaults ? undefined : { image: null, video: null });
  useEffect(() => {
    if (!hasDefaults) return;
    const controller = new AbortController();
    request('drive/export-defaults', 'GET', undefined, controller.signal).then(setDefaults).catch(err => {
      if (controller.signal.aborted) return;
      const broken = { error: 'Thư mục mặc định không dùng được: ' + err.message };
      setDefaults({ image: broken, video: broken });
    });
    return () => controller.abort();
  }, [hasDefaults]);
  return <div className="modal music-form drive-form drive-shared drive-export">
    <h2>Đưa {count} tệp lên Google Drive</h2>
    <SharedDrivePicker destination={{ count, kinds, folders, defaults, max, onSend }} onCancel={onCancel} />
  </div>;
}
