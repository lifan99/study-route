import type { Material, Snapshot } from '../api/client';
import { projectUrl } from '../api/client';
import { LearningPaths, type StudySelection } from '../study/LearningPaths';
import { studyLink, type ChatOrigin } from './navigation';

export function LearningPath({
  snapshot,
  newPath,
  origin,
  materials,
  selected,
  onStudy,
}: {
  snapshot: Snapshot;
  newPath?: boolean;
  origin?: ChatOrigin;
  materials: Material[];
  selected: string[];
  onStudy: (value: StudySelection, view?: 'study' | 'practice') => void;
}) {
  const { project, study_state, turns } = snapshot;
  return (
    <section aria-label="路径与复习">
      <div className="next-step">
        <div>
          <small>当前问题</small>
          <strong>{snapshot.prompt}</strong>
        </div>
        <a
          className="primary"
          href={studyLink(project.id, study_state === 'completed' ? 'records' : 'study', origin)}
        >
          {study_state === 'completed' ? '回看学习记录' : turns.length ? '继续学习' : '开始学习'}
        </a>
      </div>
      <LearningPaths
        newPath={newPath}
        projectId={project.id}
        endpoint={projectUrl(project.id)}
        materials={materials}
        selected={selected}
        onStudy={onStudy}
      />
    </section>
  );
}
