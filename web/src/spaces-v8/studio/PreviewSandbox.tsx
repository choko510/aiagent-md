import type { PreviewSandboxProps } from "./componentContracts";

export function PreviewSandbox(props: PreviewSandboxProps) {
  return (
    <div data-testid="v8-studio-preview-sandbox">
      Preview ({props.packageKind})
    </div>
  );
}
