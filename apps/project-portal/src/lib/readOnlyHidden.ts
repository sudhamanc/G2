/**
 * readOnlyHidden — the ONE auditable list of mutating controls hidden from
 * `internalReadOnly` callers (task 10.5; design › UI › Read-only rendering
 * mode). Every mutating control in the portal must be gated through
 * `useCapabilities().can(control)` against this list; a control missing from
 * the list is a review finding. The API's TMF 403 remains the enforcement —
 * a direct attempt (stale tab, crafted request) surfaces the API's refusal as
 * an access-refused message.
 *
 * Reviewed item-by-item against the design's control list:
 * claim, assign, transfer (project and task), recall, bypass, task
 * create/edit, checklist complete, ready-for-execution, close, rule
 * maintenance.
 */
export const readOnlyHidden = {
  claim: 'claim',
  assign: 'assign',
  transferProject: 'transfer-project',
  transferTask: 'transfer-task',
  recallTask: 'recall-task',
  bypassTask: 'bypass-task',
  taskCreate: 'task-create',
  taskEdit: 'task-edit',
  checklistComplete: 'checklist-complete',
  readyForExecution: 'ready-for-execution',
  closeProject: 'close-project',
  ruleMaintenance: 'rule-maintenance',
  // Documents & notes (change add-project-documents-and-notes): the upload
  // dialog, the note composer and the note delete are mutating controls.
  documentUpload: 'document-upload',
  noteCreate: 'note-create',
  noteDelete: 'note-delete',
} as const;

export type ReadOnlyHiddenControl = (typeof readOnlyHidden)[keyof typeof readOnlyHidden];

export const ALL_HIDDEN_CONTROLS: ReadOnlyHiddenControl[] = Object.values(readOnlyHidden);