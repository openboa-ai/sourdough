import { useState } from "react";
import { Button, Card, CodeBlock, Inline, Text } from "@openboa/yogurt";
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
    <Card
      title="Portable Company Export"
      description="Generate and download a secret-free JSON snapshot of company structure, policies, and records."
      headerAction={
        <Inline gap={8}>
          {exportPreview && (
            <Button size="compact" emphasis="soft" onClick={handleDownloadExport}>
              Download .json
            </Button>
          )}
          <Button
            size="compact"
            emphasis="filled"
            tone="brand"
            pending={exporting}
            onClick={() => void handleExport()}
          >
            Generate backup
          </Button>
        </Inline>
      }
    >
      {exportPreview ? (
        <CodeBlock code={exportPreview} language="json" />
      ) : (
        <Text variant="help">
          Credentials and private API secrets are automatically excluded from backup bundles.
        </Text>
      )}
    </Card>
  );
}
