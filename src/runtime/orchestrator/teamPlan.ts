/**
 * TeamPlan 模型 —— 照搬自 cc-haha src/shared/teamPlan.ts
 *
 * 用 zod 定义团队计划的 schema（成员 / 任务 / 运行时），供 TeamPlan 审批流使用。
 */

import { z } from 'zod'

export const teamPlanRuntimeSchema = z.object({
  providerId: z.string(),
  modelId: z.string(),
})

export const teamPlanAgentSnapshotSchema = z.object({
  agentId: z.string(),
  name: z.string(),
  agentType: z.string(),
  role: z.string().optional(),
  color: z.string().optional(),
  systemPrompt: z.string().optional(),
})

export const teamPlanMemberSchema = z.object({
  id: z.string(),
  name: z.string(),
  agentType: z.string(),
  role: z.string().optional(),
  runtime: teamPlanRuntimeSchema,
  suggestedRuntime: teamPlanRuntimeSchema.optional(),
  tools: z.array(z.string()).optional(),
  agentSnapshot: teamPlanAgentSnapshotSchema.optional(),
})

export const teamPlanTaskSchema = z.object({
  id: z.string(),
  subject: z.string(),
  description: z.string().optional(),
  assignee: z.string().optional(),
  blockedBy: z.array(z.string()).default([]),
})

export const teamPlanRecordSchema = z.object({
  schemaVersion: z.number(),
  planId: z.string(),
  sessionId: z.string(),
  teamName: z.string(),
  incarnationId: z.string(),
  revision: z.number(),
  state: z.enum(['draft', 'review_pending', 'approved', 'cancelled', 'running', 'interrupted', 'launch_failed']),
  workDir: z.string(),
  leaderRuntime: teamPlanRuntimeSchema,
  agentCatalog: z.record(z.string(), teamPlanAgentSnapshotSchema).optional(),
  members: z.array(teamPlanMemberSchema),
  tasks: z.array(teamPlanTaskSchema),
  feedback: z.string().optional(),
  createdAt: z.number(),
  updatedAt: z.number(),
})

export type TeamPlanAgentSnapshot = z.infer<typeof teamPlanAgentSnapshotSchema>
export type TeamPlanRuntime = z.infer<typeof teamPlanRuntimeSchema>
export type TeamPlanMember = z.infer<typeof teamPlanMemberSchema>
export type TeamPlanTask = z.infer<typeof teamPlanTaskSchema>
export type TeamPlanRecord = z.infer<typeof teamPlanRecordSchema>
