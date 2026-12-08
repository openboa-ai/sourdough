import { useState } from "react";
import { Badge, Button, CodeBlock, Notice } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";

export function SystemBackupTab() {
  const { connected, client, data, pushToast } = useCompany();
  const [exportPreview, setExportPreview] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const offline = !connected || !client;

  const handleExport = async () => {
    if (!client) return;
    setExporting(true);
    try {
      const bundle = await client.exportBundle();
      setExportPreview(JSON.stringify(bundle, null, 2));
      pushToast("Generated secret-free portable template export.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Template export failed.");
    } finally {
      setExporting(false);
    }
  };

  const handleDownloadExport = () => {
    if (!exportPreview) return;
    const blob = new Blob([exportPreview], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `sourdough-template-${data.status?.instance_id ?? "company"}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="sd-system-wide">
      <section className="sd-card-block" aria-label="Portable template export">
        <div className="sd-section-head">
          <div>
            <div className="sd-section-actions">
              <h2 className="sd-md-h2" style={{ margin: 0 }}>
                Portable Template Export
              </h2>
              <Badge tone="brand" dot={false}>
                Secret-free
              </Badge>
            </div>
            <p className="sd-muted-small" style={{ marginTop: 4 }}>
              Export a reusable JSON company blueprint (team roster, policies, and /repo files)
              suitable for founding another Sourdough instance via POST /v1/admin/bootstrap.
            </p>
          </div>
          <div className="sd-section-actions">
            {exportPreview && (
              <Button
                type="button"
                emphasis="quiet"
                size="compact"
                onClick={handleDownloadExport}
              >
                Download .json
              </Button>
            )}
            <Button
              type="button"
              emphasis="filled"
              size="compact"
              disabled={offline || exporting}
              onClick={() => void handleExport()}
            >
              {exporting ? "Generating…" : "Generate template export"}
            </Button>
          </div>
        </div>

        {exportPreview ? (
          <CodeBlock code={exportPreview} language="json" />
        ) : (
          <span className="sd-muted-small">
            API keys, OAuth tokens, and live SQLite operational history are automatically excluded
            from portable template exports.
          </span>
        )}
      </section>

      <section className="sd-card-block" aria-label="Operational backup">
        <div className="sd-section-head" style={{ marginBlockEnd: 0 }}>
          <div>
            <div className="sd-section-actions">
              <h2 className="sd-md-h2" style={{ margin: 0 }}>
                Operational Backup
              </h2>
              <Badge tone="neutral" dot={false}>
                Host-managed
              </Badge>
            </div>
            <p className="sd-muted-small" style={{ marginTop: 4 }}>
              Full disaster-recovery snapshots include authoritative SQLite ledger/audit state,
              the bare Git repository, and encrypted SecretStore files on the Control Plane host.
            </p>
          </div>
        </div>

        <Notice tone="neutral" title="Server-side operational snapshot boundary">
          Operational backups never stream raw database files or SecretStore material to the
          browser. Snapshot the server state directory (SQLite WAL checkpoint, /repo bare Git
          repository, and SecretStore) directly on the Plane 1 host while operations are paused or
          via host volume snapshots.
        </Notice>

        <dl className="sd-impact-dl">
          <dt>Instance</dt>
          <dd className="sd-mono">{data.status?.instance_id ?? "unconnected"}</dd>
          <dt>Repo backend</dt>
          <dd className="sd-mono">{data.status?.repo_backend ?? "local"}</dd>
          <dt>CLI export</dt>
          <dd className="sd-mono">sourdough export --output template.json</dd>
        </dl>
      </section>
    </div>
  );
}
