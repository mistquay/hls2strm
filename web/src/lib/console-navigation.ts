export type RouteParams = URLSearchParams | Record<string, string>;

export function routeHref(page: string, params?: RouteParams) {
  const query = new URLSearchParams(params).toString();
  return `#/${page}${query ? `?${query}` : ""}`;
}

export function subscriptionRoute(page: string, params: URLSearchParams) {
  return page === "libraries" && (params.has("subscription") || params.get("tab") === "subscriptions") ? "subscriptions" : page;
}

export function settingsCategory(group: string) {
  if (["sites", "fetch", "tasks"].includes(group)) return "fetch";
  if (["output", "external"].includes(group)) return "output";
  if (["play", "select", "quality", "gateway", "play-history", "delist"].includes(group)) return "playback";
  return "advanced";
}
