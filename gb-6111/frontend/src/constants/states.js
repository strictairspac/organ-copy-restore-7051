export const States = Object.freeze({
  queued: "等待执行", done: "已完成", failed: "执行失败",
  incomplete: "缺片/续验中", complete: "已找齐", ready: "已找齐", restored: "已复原",
});

export const Actions = Object.freeze({
  create_case: "登记资料", enqueue: "提交执行", done: "执行完成", failed: "执行失败", review: "复核签署",
  create_recovery: "建立双副本续办", deliver_fragments: "送达验封片段",
  resume_recovery: "恢复续办进度", restore_recovery: "找齐并复原",
});
