import React, { useEffect } from 'react';
import { createPortal } from 'react-dom';
import type { MedicalReport, TestResult, User } from '../services/api';
import { isOutOfRange, resultFlag } from '../utils/trendChart';

interface Props {
  report: MedicalReport;
  testResults: TestResult[];
  reportTypeLabel: string;
  user: User | null;
}

const FLAG_LABELS: Record<string, string> = { HIGH: 'High', LOW: 'Low', ABNORMAL: 'Abnormal', NORMAL: 'Normal' };
const SEX_LABELS: Record<string, string> = { M: 'Male', F: 'Female', O: 'Other' };

/** Day, month name, and year, so a date never reads two ways (03/04). */
function longDate(date: string | Date): string {
  const value = typeof date === 'string' ? new Date(`${date}T00:00:00`) : date;
  return value.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

/**
 * Safari, and every browser on iOS, which all print with WebKit. WebKit prints a table's head only on the
 * page the table starts on (bugs.webkit.org/17205), so the repeated head cannot give its later pages a
 * margin; these browsers get real page margins instead, and their own header and footer with them.
 */
function printsWithWebKit(): boolean {
  const agent = navigator.userAgent;
  return /AppleWebKit\//.test(agent) && !/(Chrome|Chromium|Edg|OPR)\//.test(agent);
}

/**
 * The page the browser prints for a parsed medical report: patient details, report metadata, and every
 * parsed test result with its reference range, out-of-range values highlighted in red.
 *
 * Hidden on screen and rendered beside the app, which print hides (index.css, "Health Trends print").
 */
const ReportPrint: React.FC<Props> = ({ report, testResults, reportTypeLabel, user }) => {
  const patientName = [user?.first_name, user?.last_name].filter(Boolean).join(' ') || user?.username || '';

  // The page title is what a browser prints in its header and offers as the PDF's file name.
  useEffect(() => {
    let previous = document.title;
    const before = () => {
      previous = document.title;
      document.title = [report.title, patientName, report.report_date].filter(Boolean).join(' - ');
    };
    const after = () => {
      document.title = previous;
    };
    window.addEventListener('beforeprint', before);
    window.addEventListener('afterprint', after);
    return () => {
      window.removeEventListener('beforeprint', before);
      window.removeEventListener('afterprint', after);
    };
  }, [report.title, report.report_date, patientName]);

  const flaggedCount = testResults.filter(result => isOutOfRange(resultFlag(result))).length;
  const paged = printsWithWebKit();
  const bornOn = user?.date_of_birth ? `born ${longDate(user.date_of_birth)}` : '';
  const runningLine = [patientName, bornOn].filter(Boolean).join(', ');
  const subtitle = [report.lab_name, reportTypeLabel].filter(Boolean).join(' · ');
  const reportNotes = report.notes?.trim();
  const reportText = String((report.parsed_data as { text?: unknown } | undefined)?.text ?? '').trim();

  const space = (
    <tr className="trend-print-space-row">
      <td colSpan={4}><div className="trend-print-space" /></td>
    </tr>
  );

  const classes = ['trend-print', paged && 'trend-print-paged'].filter(Boolean).join(' ');

  return createPortal(
    <div className={classes} aria-hidden>
      {/* Later in the page than index.css, so it wins over the margin of 0 there. */}
      {paged && <style>{'@media print { @page { margin: 12mm 14mm; } }'}</style>}
      <header className="trend-print-header">
        <div>
          <h1>{report.title}</h1>
          {subtitle && <p className="trend-print-tests">{subtitle}</p>}
        </div>
        <dl className="trend-print-patient">
          {patientName && <><dt>Patient</dt><dd>{patientName}</dd></>}
          {user?.date_of_birth && <><dt>Date of birth</dt><dd>{longDate(user.date_of_birth)}</dd></>}
          {user?.gender && SEX_LABELS[user.gender] && <><dt>Sex</dt><dd>{SEX_LABELS[user.gender]}</dd></>}
          {report.report_date && <><dt>Report date</dt><dd>{longDate(report.report_date)}</dd></>}
          <dt>Printed</dt><dd>{longDate(new Date())}</dd>
        </dl>
      </header>

      {reportNotes && (
        <p className="report-print-notes">
          <strong>Notes:</strong> {reportNotes}
        </p>
      )}

      {testResults.length === 0 && reportText ? (
        <section className="report-print-text-section">
          <h2>Report text</h2>
          <pre className="report-print-text">{reportText}</pre>
        </section>
      ) : (
        <table className="trend-print-table">
          <colgroup>
            <col className="report-print-col-test" />
            <col className="report-print-col-result" />
            <col />
            <col className="trend-print-col-flag" />
          </colgroup>
          <thead>
            {space}
            <tr className="trend-print-running">
              <td colSpan={4}>
                <strong>{report.title}</strong>
                {runningLine && <span> · {runningLine}</span>}
              </td>
            </tr>
            <tr>
              <th>Test</th>
              <th>Result</th>
              <th>Reference range</th>
              <th>Flag</th>
            </tr>
          </thead>
          <tbody>
            {testResults.length === 0 ? (
              <tr>
                <td colSpan={4} className="trend-print-empty">No test results.</td>
              </tr>
            ) : (
              testResults.map(result => {
                const flag = resultFlag(result);
                const flagged = isOutOfRange(flag);
                return (
                  <tr key={result.id} className={flagged ? 'trend-print-flagged' : undefined}>
                    <td>
                      {result.test_name}
                      {result.notes?.trim() && (
                        <span className="trend-print-cell-range">{result.notes.trim()}</span>
                      )}
                    </td>
                    <td className="trend-print-value">
                      {result.value}{result.unit ? ` ${result.unit}` : ''}
                    </td>
                    <td>{result.reference_range || '—'}</td>
                    <td className="trend-print-flag">
                      {flag ? FLAG_LABELS[flag] ?? flag : '—'}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
          <tbody>
            <tr className="trend-print-notes">
              <td colSpan={4}>
                <footer className="trend-print-footer">
                  {flaggedCount > 0
                    ? `${flaggedCount} result${flaggedCount !== 1 ? 's' : ''} outside the reference range, shown in red. `
                    : 'No result is flagged outside its reference range. '}
                  Each value is read against the reference range printed beside it; a result without a readable
                  range keeps the flag stored for it (the lab&apos;s, or the usual adult range for that test).
                </footer>
              </td>
            </tr>
          </tbody>
          <tfoot>{space}</tfoot>
        </table>
      )}
    </div>,
    document.body,
  );
};

export default ReportPrint;
