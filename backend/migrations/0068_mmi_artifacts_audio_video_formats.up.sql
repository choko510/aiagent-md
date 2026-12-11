-- 0068_mmi_artifacts_audio_video_formats: Allow isolated ASR audio/video formats in agent.mmi_artifacts.detected_format.
ALTER TABLE agent.mmi_artifacts
  DROP CONSTRAINT IF EXISTS mmi_artifacts_detected_format_check;

ALTER TABLE agent.mmi_artifacts
  ADD CONSTRAINT mmi_artifacts_detected_format_check
  CHECK (detected_format IN (
    'pdf','png','jpeg','webp','csv','tsv','xlsx','docx','pptx',
    'wav','mp3','m4a','flac','ogg','webm','mp4','mkv','mov'
  ));
