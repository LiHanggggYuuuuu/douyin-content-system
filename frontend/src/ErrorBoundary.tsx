import { Component, type ErrorInfo, type ReactNode } from "react";

// 页面级错误边界。
//
// 为什么必须有：某个页面在渲染时抛错（例如读了一个后端根本不存在的字段，
// `undefined.length`），React 会**卸载整棵树** —— 症状是**整页白屏**，
// 连侧栏导航都不剩，控制台里才有真因。
// 2026-10-01 点测实测：候选池页访问了 `health.channels.items`（后端返回的是
// `channels`）⇒ 4 张截图 MD5 完全相同，全是空白页 —— 只凭截图根本看不出
// 是"哪个页面、哪一行"坏的。
//
// 错误边界把这件事变成**页面上可读的一行**：页面名字 + 错误信息 + 重试按钮。
// 它不掩盖缺陷（错误照旧上报控制台），只是不让一个页面的错吃掉整个应用外壳。
interface Props {
  /** 出错时显示在提示里的页面名（便于定位是哪张页面崩的）。 */
  name: string;
  children: ReactNode;
}

interface State {
  error: Error | null;
}

export default class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // 保留原始堆栈：边界是给人看的提示，不是把错误吞掉。
    console.error(`[ErrorBoundary:${this.props.name}]`, error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="card" style={{ borderColor: "var(--bad)" }}>
        <div style={{ color: "var(--bad)", fontWeight: 600 }}>
          页面「{this.props.name}」渲染失败
        </div>
        <div className="row-sub" style={{ marginTop: 6 }}>
          {this.state.error.message}
        </div>
        <div className="row-sub" style={{ marginTop: 6 }}>
          这是页面级故障，其它页面不受影响。详细信息在浏览器控制台里。
        </div>
        <button
          className="btn"
          style={{ marginTop: 10 }}
          onClick={() => this.setState({ error: null })}
        >
          重试
        </button>
      </div>
    );
  }
}
