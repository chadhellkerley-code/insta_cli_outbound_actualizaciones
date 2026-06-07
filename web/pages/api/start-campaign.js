export default async function handler(req, res) {
  if (req.method !== 'POST') {
    res.setHeader('Allow', ['POST']);
    return res.status(405).end(`Method ${req.method} Not Allowed`);
  }
  try {
    // Forward the body to the worker service.  In a real implementation the
    // body could contain account IDs, message templates, etc.
    const workerUrl = process.env.NEXT_PUBLIC_WORKER_URL;
    const response = await fetch(`${workerUrl}/start-campaign`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(req.body || {})
    });
    const data = await response.json();
    return res.status(response.status).json(data);
  } catch (err) {
    console.error(err);
    return res.status(500).json({ error: 'No se pudo contactar al worker' });
  }
}