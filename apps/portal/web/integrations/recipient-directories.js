import { searchCaipePeople } from "./caipe/people.js";

// Directory adapters return [{email, name?}] and accept an AbortSignal.
const directories = new Map([["caipe", searchCaipePeople]]);

export function recipientDirectory(key, providers = directories) {
  return providers.get(key) ?? null;
}
