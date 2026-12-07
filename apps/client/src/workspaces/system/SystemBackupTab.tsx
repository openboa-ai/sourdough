import { useState } from "react";
import { Button, CodeBlock } from "@openboa/yogurt";
import { useCompany } from "../../state/companyStore";

export function SystemBackupTab() {
  const { client, data, pushToast } = useCompany();
  const [exportPreview, setExportPreview] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);

  const handleExport = async () => {
    if (!client) return;
    setExporting(true);
    try {
      const bundle = await client.exportBundle();
      setExportPreview(JSON.stringify(bundle, null, 2));
      pushToast("Generated secret-free backup bundle.");
    } catch (err) {
      pushToast(err instanceof Error ? err.message : "Backup export failed.");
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
    a.download = `sourdough-backup-${data.status?.instance_id ?? "company"}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="sd-system-inner">
      <div className="sd-section-head">
        <div>
          <h2 className="sd-md-h2" style={{ margin: 0 }}>
            Portable Company Export
          </h2>
          <p className="sd-muted-small" style={{ marginTop: 4 }}>
            Generate a secret-free JSON snapshot of company structure, policies, and records.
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
            disabled={exporting}
            onClick={() => void handleExport()}
          >
            {exporting ? "Generating…" : "Generate backup"}
          </Button>
        </div>
      </div>

      {exportPreview ? (
        <CodeBlock code={exportPreview} language="json" />
      ) : (
        <div className="sd-card-block">
          <span className="sd-muted-small">
            Credentials and private API secrets are automatically excluded from backup bundles.
          </span>
        </div>
      )}
    </div>
  );
}
