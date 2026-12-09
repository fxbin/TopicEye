# Agent Note: 验证通过的 PR 由 agent 自行合并

Status: implemented — 所有者 2026-12-09 定；随 #257 写入 AGENTS.md 第二节第 2 条与 4.1

## Problem

此前「合并 PR」逐次审批。PR #243 在 2026-11-07 已 CI 8/8 全绿、独立评审通过，仍等到
2026-12-08 所有者一次性批准才合并，关联 issue 跟着挂了一个月。

所有者 2026-12-09 指示：agent 验证通过的 PR 直接自动合并，不必每次请示。这条只留在对话或
agent 自己的记忆里不够——AGENTS.md 是每个会话开场读到的契约，不改就还是旧规则。

## Decision

- 合并闸门改为看验证结果。三项齐备即由 agent 自行合并：CI 全绿；本地按 AGENTS.md 3.2
  跑过相关回归；承载行为变更的 PR 已有独立复核，且复核发现的问题已处置。
- 任一项不成立就不合并，把现状报给所有者定。预存红算不成立：合并一个红着的门禁等于替
  所有者接受风险，agent 不做这个判断。
- 不变的闸门：直推 main、force-push、删除提交/历史改写、数据库迁移与生产操作仍逐次审批。
  合并后的核对（main push CI 与关联 issue，见 [PR 合并不等于 issue 关闭](2026-09-29-pr-merge-does-not-close-issue.md)）照旧。
- 定时或无人值守的工作流若自带更严的合并约定，从其约定。每周竞品功能雷达目前写明不自动
  合并，本次没有改它。

「验证通过」的三项是 agent 按 AGENTS.md 4.4 既有的 Verifier 契约落定的，所有者原话没有逐项
列。要放宽或收紧，改 AGENTS.md 4.1 即可。

## Alternatives considered

- 只记进 agent 的记忆，不改 AGENTS.md：否决。别的会话和别的 agent 读不到，旧规则继续生效。
- 保留逐次审批，只对某一次放行：否决。所有者要的是改成长期约定。
- 预存红且与本 PR 无关时也自行合并：否决。同一天 #253 / #254 的 security-scan 是 main 既有
  的依赖告警，当时仍是先停下报告、由所有者决定合并。
- 用 GitHub 的 auto-merge 代替 agent 判断：未采用。它只认 CI 变绿，看不到独立复核是否完成、
  验证是否只到 mock。

## Consequences

- 提速的代价是合并前少了所有者这一眼。兜底是合并后核对 main push CI，出问题按常规提
  revert PR。
- 行为变更类 PR 的独立复核从评审意见变成合并的前置条件，子代理额度要提前留出来。
- 再议条件：出现因自行合并引入的回归，或所有者改回逐次审批。

## Verification

- `cd backend && uv run python scripts/check_agent_docs.py`：AGENTS.md 引用与 make 目标存在。
- `verify_agent_notes.py --repo-root .`（virtual-intelligent-dev-team skill）：目录、Status 与链接通过。
