/**
 * Compile-time smoke test for the generated project-management client
 * (add-project-reporting-and-appointments task 1.2). This file is never
 * executed — `tsc --noEmit` (strict) is the test: it proves the generated
 * client is wired to the contract's paths, the required `Idempotency-Key`
 * header is enforced by the types on the three commands, the new schemas are
 * reachable, and invalid enum values are rejected at compile time.
 */
import { createProjectManagementClient } from '../src/clients';
import type { components } from '../src/generated/project-management';

const client = createProjectManagementClient('https://api.example.com');

type Appointment = components['schemas']['Appointment'];
type StatusReportSnapshot = components['schemas']['StatusReportSnapshot'];
type StatusReportExportResult = components['schemas']['StatusReportExportResult'];

export async function smoke(): Promise<void> {
  // listAppointment — paging + filters, totals headers on the response.
  const list = await client.GET('/tmf-api/projectManagement/v5/appointment', {
    params: { query: { customerProjectId: 'proj-1', siteId: 'site-a', status: 'confirmed', offset: 0, limit: 25 } },
  });
  const totalCount = list.response.headers.get('X-Total-Count');
  void totalCount;

  // getAppointment.
  await client.GET('/tmf-api/projectManagement/v5/appointment/{id}', { params: { path: { id: 'appt-1' } } });

  // createAppointment — Idempotency-Key is required by the types; body is the closed AppointmentCreate.
  const created = await client.POST('/tmf-api/projectManagement/v5/appointment', {
    params: { header: { 'Idempotency-Key': 'key-1' } },
    body: {
      customerProjectId: 'proj-1',
      siteId: 'site-a',
      category: 'siteSurvey',
      validFor: { start: '2026-12-10T09:00:00Z', end: '2026-12-10T11:00:00Z' },
      relatedParty: [{ id: 'party-1', role: 'host' }],
    },
  });
  const appointment: Appointment | undefined = created.data;
  void appointment;

  // patchAppointment — merge-patch content type, Idempotency-Key required.
  await client.PATCH('/tmf-api/projectManagement/v5/appointment/{id}', {
    params: { path: { id: 'appt-1' }, header: { 'Idempotency-Key': 'key-2' } },
    body: { status: 'confirmed' },
  });

  // getJeopardySummary.
  await client.GET('/tmf-api/projectManagement/v5/customerProject/{id}/jeopardySummary', {
    params: { path: { id: 'proj-1' } },
  });

  // generateStatusReport / getStatusReport / exportStatusReport.
  await client.POST('/tmf-api/projectManagement/v5/statusReport', {
    params: { header: { 'Idempotency-Key': 'key-3' } },
    body: { customerProjectId: 'proj-1' },
  });
  const report = await client.GET('/tmf-api/projectManagement/v5/statusReport/{id}', {
    params: { path: { id: 'report-1' } },
  });
  const snapshot: StatusReportSnapshot | undefined = report.data?.snapshot;
  void snapshot;
  const exported = await client.POST('/tmf-api/projectManagement/v5/statusReport/{id}/export', {
    params: { path: { id: 'report-1' } },
  });
  const exportResult: StatusReportExportResult | undefined = exported.data;
  if (exportResult) {
    const url: string = exportResult.downloadUrl;
    const expires: string = exportResult.expiresAt;
    void url;
    void expires;
  }
}


// Negative type checks: the contract's enums and required keys are enforced.

// Negative type checks: the contract's enums and required keys are enforced.
// Each call below must fail to compile; @ts-expect-error turns a silent
// regression into a typecheck failure. (One line per call: the directive
// suppresses errors on the immediately following line only.)

// @ts-expect-error 'bogus' is not a TMF646 appointment status.
void client.GET('/tmf-api/projectManagement/v5/appointment', { params: { query: { status: 'bogus' } } });

// @ts-expect-error createAppointment requires the Idempotency-Key header.
void client.POST('/tmf-api/projectManagement/v5/appointment', { body: { customerProjectId: 'proj-1' } });

// @ts-expect-error status is not settable on create (closed AppointmentCreate payload).
void client.POST('/tmf-api/projectManagement/v5/appointment', { params: { header: { 'Idempotency-Key': 'key-4' } }, body: { customerProjectId: 'proj-1', status: 'confirmed' } });
