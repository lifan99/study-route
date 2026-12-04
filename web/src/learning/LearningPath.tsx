import type { Material, Snapshot } from '../api/client';
import { projectUrl } from '../api/client';
import { LearningPaths, type StudySelection } from '../study/LearningPaths';
import { projectLink } from './navigation';

export function LearningPath({
  snapshot,
  materials,
  selected,
  onStudy,
}: {
  snapshot: Snapshot;
  materials: Material[];
  selected: string[];
  onStudy: (value: StudySelection, view?: 'study' | 'practice') => void;
}) {
  const { project, study_state, turns } = snapshot;
  return (
    <section aria-label="掌握路径">
      <div className="next-step">
        <div>
          <small>当前问题</small>
          <strong>{snapshot.prompt}</strong>
        </div>
        <a
          className="primary"
          href={projectLink(project.id, study_state === 'completed' ? 'records' : 'study')}
        >
          {study_state === 'completed' ? '回看学习记录' : turns.length ? '继续学习' : '开始学习'}
        </a>
      </div>
      <LearningPaths
        projectId={project.id}
        endpoint={projectUrl(project.id)}
        materials={materials}
        selected={selected}
        onStudy={onStudy}
      />
    </section>
  );
}
