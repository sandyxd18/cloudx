export const MAX_INSTANCES = 20   // compute-api's limit per request

// What the "Instance count" field adds to POST /servers. The API names the instances NAME-1 .. NAME-N and makes all or none.
export function launchCount(text) {
  const count = String(text).trim() === '' ? 1 : Number(text)
  if (!Number.isInteger(count) || count < 1 || count > MAX_INSTANCES) {
    return { error: `Instance count must be between 1 and ${MAX_INSTANCES}.` }
  }
  return { count, fields: count === 1 ? {} : { min_count: count, max_count: count } }
}
