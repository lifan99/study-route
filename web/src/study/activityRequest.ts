export async function repeatableRequest<T>(
  key: string,
  body: object,
  send: (id: string) => Promise<T>,
  payloadField: 'text' | 'encoded' = 'text',
): Promise<T> {
  const text = JSON.stringify(body);
  const previous = JSON.parse(sessionStorage.getItem(key) || 'null');
  const id: string = previous?.[payloadField] === text ? previous.id : crypto.randomUUID();
  const saved = JSON.stringify({ [payloadField]: text, id });
  sessionStorage.setItem(key, saved);
  const result = await send(id);
  if (sessionStorage.getItem(key) === saved) sessionStorage.removeItem(key);
  return result;
}
