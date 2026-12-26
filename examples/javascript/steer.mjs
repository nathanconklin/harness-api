// Pass the turn token displayed when the user submitted the message.
// Store a randomUUID() per intervention and reuse that key for network retries.
export async function steer({ baseURL, apiKey, runId, turnId, key, message }) {
  const url = new URL(baseURL)
  if (url.protocol !== "https:" || !/^run_[a-f0-9]{32}$/.test(runId) || !turnId || !key) {
    throw Error("Supply an HTTPS API base, run ID, turn ID and retry key")
  }
  url.pathname = url.pathname.replace(/\/$/, "") + "/harness/runs/" + runId + "/steer"
  const response = await fetch(url, {
    method: "POST", redirect: "error",
    headers: {
      "Content-Type": "application/json", Authorization: "Bearer " + apiKey,
      "X-Harness-Turn-Id": turnId, "Idempotency-Key": key
    },
    body: JSON.stringify({ message })
  })
  if (!response.ok) throw Error("Steering returned HTTP " + response.status)
  return response.json() // Follow the returned ID in the event stream.
}
