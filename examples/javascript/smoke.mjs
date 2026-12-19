import OpenAI from "openai"
import assert from "node:assert/strict"
import { randomUUID } from "node:crypto"
import { writeFile } from "node:fs/promises"

const { HARNESS_API_KEY: apiKey, HARNESS_BASE_URL: baseURL } = process.env
if (!apiKey || !baseURL || !baseURL.startsWith("https://")) throw Error("Configure a key and HTTPS URL")

const client = new OpenAI({ apiKey, baseURL, maxRetries: 0, timeout: 600000 })
const models = new Set((await client.models.list()).data.map(m => m.id))
const model = process.env.HARNESS_ROUTE ?? "harness-api/codex"
const route = await client.models.retrieve(model)
assert(models.has(route.id))

const { response, data } = await client.chat.completions.create({
  model, messages: [{ role: "user", content: "Reply with a short greeting." }]
}, { headers: { "Idempotency-Key": randomUUID() } }).withResponse()
const conversation = response.headers.get("X-Harness-Conversation-Id")
assert(conversation && data.choices[0].message.content)
console.log("Reopen", conversation)

const headers = { "X-Harness-Conversation-Id": conversation }
if (process.env.HARNESS_UNDERLYING_MODEL) {
  headers["X-Harness-Underlying-Model"] = process.env.HARNESS_UNDERLYING_MODEL
}
let content = ""
for await (const chunk of await client.chat.completions.create({
  model, messages: [{ role: "user", content: "Reply with one word." }], stream: true
}, { headers })) {
  content += chunk.choices[0]?.delta.content ?? ""
}
assert(content.length > 0)
const result = await client.responses.create({ model, conversation, input: "Reply with a short sentence." })
assert(result.output_text.length > 0)
let complete = false
for await (const event of await client.responses.create({
  model, previous_response_id: result.id, input: "Summarize.", stream: true
})) {
  if (event.type === "response.completed") complete = true
}
assert(complete)

if (process.env.HARNESS_IMAGE_TEST === "1") {
  const id = randomUUID()
  const args = {
    model: "harness-api-codex-image",
    prompt: "An autumn view of a university campus in watercolor",
    n: 1, size: "1024x1024", quality: "auto", output_format: "png"
  }
  const options = { headers: { "Idempotency-Key": id } }
  const image = await client.images.generate(args, options)
  const buf = Buffer.from(image.data[0].b64_json, "base64")
  assert.equal(buf.subarray(0, 8).toString("hex"), "89504e470d0a1a0a")
  assert.equal(buf.readUInt32BE(16), 1024)
  assert.equal(buf.readUInt32BE(20), 1024)
  const retry = await client.images.generate(args, options)
  assert.equal(retry.data[0].b64_json, image.data[0].b64_json)
  await writeFile(process.env.HARNESS_OUTPUT ?? "campus.png", buf, { flag: "wx" })
}
