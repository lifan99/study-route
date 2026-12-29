import { Component, lazy, Suspense } from 'react';

const ChatAnswer = lazy(() => import('./ChatAnswer'));

// A failed renderer or unavailable chunk must not take down the task controls.
export class AnswerBody extends Component<{text:string}> {
  state = {failed:false};
  static getDerivedStateFromError() { return {failed:true}; }

  render() {
    const {text} = this.props;
    const plain = <p className="verbatim">{text}</p>;
    return <div className="chat-answer">{this.state.failed ? plain :
      <Suspense fallback={plain}><ChatAnswer text={text} /></Suspense>}
    </div>;
  }
}
