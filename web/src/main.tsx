import { browserStore, guardPrivatePage, privatePage } from './browserSession';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import './style.css';
import './shell/workspace.css';
import './study/chat.css';
import './study/learning.css';
import './study/desks.css';
import './study/organizer.css';

const root = document.getElementById('root')!;
function hasStorageAccess() {
  try {
    return Boolean(browserStore.tab && browserStore.local);
  } catch {
    return false;
  }
}

if (!privatePage && !hasStorageAccess()) {
  root.textContent = '浏览器禁止访问站点存储。请允许本站使用存储后刷新页面。';
} else {
  const app = createRoot(root);
  guardPrivatePage(root, () => app.unmount());
  // A source opened in its own tab must disappear with the same session as the workspace.
  app.render(privatePage && location.pathname.startsWith('/api/')
    ? <iframe title="原文预览" src={location.href}
        style={{position:'fixed', inset:0, width:'100%', height:'100%', border:0}} />
    : <App />);
}
