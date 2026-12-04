import { useEffect, useRef, useState } from 'react';

// Go through the app URL again if S3 expires during a later seek.
export function MediaPlayer({ item, playerRef, start = 0 }) {
  const node = useRef(null);
  const [version, setVersion] = useState(0);
  const [failed, setFailed] = useState(false);
  const resume = useRef({ time: start, playing: false });
  const playing = useRef(false);
  const mediaUrl = item.media_url || '/api/items/' + encodeURIComponent(item.id) + '/media';
  const url = version ? mediaUrl + (mediaUrl.includes('?') ? '&' : '?') + 'renew=' + version : mediaUrl;
  useEffect(() => {
    if (node.current?.readyState >= 1) node.current.currentTime = start;
    resume.current.time = start;
  }, [start]);
  const props = {
    controls: true, preload: 'metadata', src: url,
    ref: element => { node.current = element; if (playerRef) playerRef.current = element; },
    onLoadedMetadata: e => {
      const player = e.currentTarget;
      if (Number.isFinite(player.duration)) {
        player.currentTime = Math.min(resume.current.time, player.duration);
      }
      if (resume.current.playing) player.play().catch(() => {});
    },
    onPlay: () => { playing.current = true; },
    onPause: () => { playing.current = false; },
    onTimeUpdate: e => { if (e.currentTarget.readyState) resume.current.time = e.currentTarget.currentTime; },
    onError: () => {
      if (version) { setFailed(true); return; }
      resume.current.playing = playing.current;
      setVersion(1);
    },
  };
  return <>{item.media === 'video' ? <video {...props} playsInline poster={item.thumb_url}
    style={item.width > 0 && item.height > 0 ? { aspectRatio: item.width + ' / ' + item.height } : undefined} /> : <audio {...props} />}
    {failed && <span role="alert">Chưa phát được tệp. <button type="button" className="btn press" onClick={() => { setFailed(false); setVersion(v => v + 1); }}>Tải lại</button></span>}
  </>;
}
