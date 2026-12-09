# project-management

Customer-project core component (add-project-management-core): the TMF630-conformant
`customerProject` resource and its sub-resources (`projectSite`, `milestone` read-only;
`raItem`, `projectTask` PM-managed) under `/tmf-api/projectManagement/v5`, the
event-fed projection from product-ordering events, and the five
`galaxy.project-management.*` outbox events.

Full documentation lands with the docs stage (task 10.1). Entry points:
`project_management.router.handler` (API) and `project_management.consumer.handler`
(SQS ESM).
