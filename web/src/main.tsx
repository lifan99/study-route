import { guardPrivatePage, privatePage } from './browserSession';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { migrateStorage } from './migrateStorage';
import './style.css';
import './shell/workspace.css';
import './study/chat.css';
import './study/learning.css';
import './study/desks.css';
import './study/organizer.css';

const root = document.getElementById('root')!;
try {
  if (!privatePage) {
    migrateStorage(sessionStorage);
    migrateStorage(localStorage);
  }
} catch {
  root.textContent = '无法迁移浏览器中的学习记录。请允许本站存储并确认空间充足，保留原数据后刷新。';
  throw new Error('StudyRoute storage upgrade failed');
}
const app = createRoot(root);
guardPrivatePage(root, () => app.unmount());
// A source opened in its own tab must disappear with the same session as the workspace.
app.render(privatePage && location.pathname.startsWith('/api/')
  ? <iframe title="原文预览" src={location.href}
      style={{position:'fixed', inset:0, width:'100%', height:'100%', border:0}} />
  : <App />);
