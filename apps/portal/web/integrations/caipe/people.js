// The embedded portal and the host directory share the browser's Grid session.
export async function searchCaipePeople(query, signal) {
  const params = new URLSearchParams({q:query});
  const response = await fetch("/api/users/search?" + params, {
    credentials:"same-origin", mode:"same-origin", redirect:"error", cache:"no-store", signal,
  });
  if (!response.ok) return [];
  const {data} = await response.json();
  return Array.isArray(data) ? data.filter(person => typeof person?.email === "string") : [];
}
