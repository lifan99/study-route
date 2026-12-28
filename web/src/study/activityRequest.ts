import { browserStore } from '../browserSession.ts';
export async function repeatableRequest<T>(
  key: string,
  body: object,
  send: (id: string) => Promise<T>,
  payloadField: 'text' | 'encoded' = 'text',
): Promise<T> {
  const text = JSON.stringify(body);
  const previous = JSON.parse(browserStore.tab.getItem(key) || 'null');
  const id: string = previous?.[payloadField] === text ? previous.id : crypto.randomUUID();
  const saved = JSON.stringify({ [payloadField]: text, id });
  browserStore.tab.setItem(key, saved);
  const result = await send(id);
  if (browserStore.tab.getItem(key) === saved) browserStore.tab.removeItem(key);
  return result;
}
