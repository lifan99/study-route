export function publicLink(value: string): string | undefined {
  try {
    const url = new URL(value);
    if (!url.username && !url.password && (url.protocol === 'https:' || url.protocol === 'http:')) return url.href;
  } catch {
    // Keep the saved quote readable when a historical URL is incomplete.
  }
}
