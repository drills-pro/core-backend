-- migrate:up
-- Static, UI-only estimate of GPU minutes a run of a preset typically uses, shown as a cold-start warning in the training
-- wizard. Admission never reads it: the free-plan cap uses actual metered usage and the remaining credit.
ALTER TABLE task_presets ADD COLUMN estimated_gpu_minutes integer NOT NULL DEFAULT 0 CHECK (estimated_gpu_minutes >= 0);

UPDATE task_presets SET estimated_gpu_minutes = CASE
  WHEN task = 'image-classification' AND name = 'small' THEN 15
  WHEN task = 'image-classification' AND name = 'medium' THEN 25
  WHEN task = 'image-classification' AND name = 'large' THEN 45
  WHEN task = 'object-detection' AND name = 'small' THEN 30
  WHEN task = 'object-detection' AND name = 'medium' THEN 45
  WHEN task = 'object-detection' AND name = 'large' THEN 70
  WHEN task = 'text-classification' AND name = 'small' THEN 10
  WHEN task = 'text-classification' AND name = 'medium' THEN 20
  WHEN task = 'text-classification' AND name = 'large' THEN 35
  ELSE 0
END;

-- migrate:down
ALTER TABLE task_presets DROP COLUMN estimated_gpu_minutes;
