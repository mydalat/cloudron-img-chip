import { StrictMode, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'

// Placeholder until the approved interface is wired to the API.
function App() {
  const [status, setStatus] = useState(null)
  useEffect(() => {
    fetch('/api/status').then((r) => r.json()).then(setStatus).catch(() => setStatus({ error: true }))
  }, [])
  return (
    <main style={{ fontFamily: 'system-ui, sans-serif', padding: 24 }}>
      <h1>img.chip</h1>
      {status && !status.error && <p>{status.s3_configured ? 'S3 đã cấu hình' : 'Chưa cấu hình S3'}</p>}
    </main>
  )
}

createRoot(document.getElementById('root')).render(<StrictMode><App /></StrictMode>)
