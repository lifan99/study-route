import { useState } from 'react';
import type { Project } from '../api/client';
import { Icon } from '../ui/Icon';
import { projectLink } from './navigation';

export function Overview({ projects, readOnly = false }: { projects: Project[]; readOnly?: boolean }) {
  const [search, setSearch] = useState('');
  const [filter, setFilter] = useState<'all' | 'path' | 'practice'>('all');
  const matches = projects.filter((p) =>
    (p.title + ' ' + p.goal).toLowerCase().includes(search.trim().toLowerCase()),
  );
  return (
    <section className="overview-page" aria-label="全部工作区">
      <header className="overview-heading">
        <div>
          <span className="eyebrow">工作区</span>
          <h1>全部工作区</h1>
          <p>为不同的学习目标保留各自的工作区、资料和对话。</p>
        </div>
        {!readOnly && <a className="primary" href="#/new">
          <Icon name="plus" size={16} />新建工作区
        </a>}
      </header>
      <div className="overview-tools">
        <div className="filters" aria-label="活动类型">
          {(
            [
              ['all', '全部学习'],
              ['path', '掌握路径'],
              ['practice', '练习'],
            ] as const
          ).map(([key, label]) => (
            <button key={key} aria-pressed={filter === key} onClick={() => setFilter(key)}>
              {label}
            </button>
          ))}
        </div>
        <input
          className="search"
          type="search"
          aria-label="搜索学习内容"
          placeholder="搜索工作区或学习内容"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>
      <h2 className="shelf-heading">学习入口</h2>
      <div className="activity-grid">
        {matches.flatMap((p) =>
          (['chat', 'path', 'practice'] as const)
            .filter((type) => filter === 'all' ? type === 'chat' : filter === type)
            .map((type) => (
              <a className="activity" href={projectLink(p.id, type)} key={p.id + type}>
                <span className="tile-icon">
                  <Icon name={type === 'path' ? 'target' : type === 'chat' ? 'chat' : 'notes'} size={21} />
                </span>
                <span className="tile-body">
                  <strong>{p.title}</strong>
                  <small>{type === 'chat' ? '普通聊天' : type === 'path' ? '掌握路径' : '练习'}</small>
                  {filter === 'all' && p.goal && <span className="tile-goal" aria-hidden="true">{p.goal}</span>}
                </span>
                <Icon name="right" size={15} />
              </a>
            )),
        )}
      </div>
      {!projects.length ? (
        <div className="overview-empty">
          <Icon name="book" size={26} />
          <h2>还没有工作区</h2>
          {!readOnly && <a className="primary" href="#/new">
            创建第一个工作区 <Icon name="arrow" size={15} />
          </a>}
        </div>
      ) : (
        !matches.length && <p className="empty">没有找到匹配的学习活动。</p>
      )}
    </section>
  );
}
