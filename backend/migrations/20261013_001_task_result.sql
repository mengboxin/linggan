-- Phase 1 P1-3: 任务表增加 result 字段，支持 PG 作为唯一真相源
-- 任务结果不再仅存 Redis，PG 也保存完整结果，确保 Redis 丢失后可恢复

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS result JSONB;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_tasks_updated_at ON tasks (updated_at DESC);
