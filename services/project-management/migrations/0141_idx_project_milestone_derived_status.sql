-- 0141 — the project_milestone.derived_status index (add-four-date-model,
-- design › project-management DDL): serves the closed-enum derivedStatus
-- filter on the milestone list with a typed, parameterized predicate. One
-- DDL statement per file.
CREATE INDEX ASYNC project_milestone_derived_status_idx
ON project_milestone (derived_status);
