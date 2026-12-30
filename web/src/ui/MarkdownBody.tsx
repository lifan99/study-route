import { Component, lazy, Suspense } from 'react';

const MarkdownContent = lazy(() => import('./MarkdownContent'));

// A failed renderer or unavailable chunk must not take down the task controls.
export class MarkdownBody extends Component<{text:string; className?:string}> {
  state = {failed:false};
  static getDerivedStateFromError() { return {failed:true}; }

  render() {
    const {text, className} = this.props;
    return <div className={className ? 'markdown-body ' + className : 'markdown-body'}>
      {this.state.failed ? <p className="verbatim">{text}</p> :
        <Suspense fallback={<p aria-busy="true" className="muted">正在排版…</p>}>
          <MarkdownContent text={text} />
        </Suspense>}
    </div>;
  }
}
