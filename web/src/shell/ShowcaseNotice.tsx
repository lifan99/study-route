/** The visitor gateway marks only its own index page; an owner install has no guest entry. */
export function ShowcaseNotice({readOnly}: {readOnly?: boolean}) {
  const mode = document.querySelector<HTMLMetaElement>('meta[name="studyroute-trial"]')?.content;
  if (mode === 'guest') return <p className="sample-notice">临时试用 · 使用你自己的 DeepSeek Key。 <a href="/_trial">管理或退出试用</a></p>;
  if (!readOnly) return null;
  return <p role="note" className="sample-notice">共享样例 · 只读。这里只展示示例数据，不能发送消息或保存更改。{mode === 'sample' && <> <a href="/_trial">使用自己的 API Key 试用</a></>}</p>;
}
