import { RefreshCw } from "lucide-react";
import Banner from "./ui/Banner";
import Button from "./ui/Button";

export const PREVIEW_BANNER_TEXT = "Backend offline — viewing fixture preview";

interface PreviewBannerProps {
  onReconnect: () => void;
  reconnecting?: boolean;
  className?: string;
}

export default function PreviewBanner({ onReconnect, reconnecting = false, className }: PreviewBannerProps) {
  return (
    <Banner
      variant="preview"
      className={className}
      title={PREVIEW_BANNER_TEXT}
      action={
        <Button variant="secondary" onClick={onReconnect} disabled={reconnecting}>
          <RefreshCw aria-hidden="true" size={14} />
          {reconnecting ? "Reconnecting…" : "Reconnect"}
        </Button>
      }
    />
  );
}
