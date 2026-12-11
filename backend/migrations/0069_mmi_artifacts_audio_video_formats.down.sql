-- Revert 0069_mmi_artifacts_audio_video_formats
ALTER TABLE agent.mmi_artifacts
  DROP CONSTRAINT IF EXISTS mmi_artifacts_detected_format_check;

ALTER TABLE agent.mmi_artifacts
  ADD CONSTRAINT mmi_artifacts_detected_format_check
  CHECK (detected_format IN ('pdf','png','jpeg','webp','csv','tsv','xlsx','docx','pptx'));
