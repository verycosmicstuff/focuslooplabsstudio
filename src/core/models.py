from pydantic import BaseModel
from typing import Optional, List, Dict, Any

class SourceCreate(BaseModel):
    path: str
    label: str
    drive_type: Optional[str] = "LOCAL"
    excluded_paths: Optional[List[str]] = []
    volume_uuid: Optional[str] = None
    alternate_paths: Optional[List[str]] = []

class SourceExclusionsUpdate(BaseModel):
    excluded_paths: List[str]
    purge_indexed: Optional[bool] = True

class SourceUpdate(BaseModel):
    label: Optional[str] = None
    drive_type: Optional[str] = None

class SourceResponse(BaseModel):
    id: int
    path: str
    label: str
    drive_type: str
    total_bytes: int
    free_bytes: int
    is_online: bool
    excluded_paths: Optional[List[str]] = []
    volume_uuid: Optional[str] = None
    alternate_paths: Optional[List[str]] = []
    last_scanned: Optional[str] = None
    file_count: Optional[int] = 0
    total_media_size: Optional[int] = 0

class FileItem(BaseModel):
    id: int
    source_id: int
    rel_path: str
    abs_path: str
    filename: str
    ext: str
    size_bytes: int
    media_type: str
    fast_hash: Optional[str] = None
    full_hash: Optional[str] = None
    pair_id: Optional[str] = None
    has_sidecar: Optional[bool] = False
    sidecar_path: Optional[str] = None
    blur_score: Optional[float] = None
    is_blurry: Optional[bool] = None
    burst_group: Optional[str] = None
    is_burst_best: Optional[bool] = None
    disposition: Optional[str] = "review"

class TranscodeRequest(BaseModel):
    file_ids: List[int]
    profile: str = "nvenc_hq_10bit"
    mode: str = "parallel" # parallel, replace_backup, in_place
    output_dir: Optional[str] = None

class CullingAction(BaseModel):
    file_ids: List[int]
    action: str # "trash", "quarantine", "keep", "review"
    include_sidecars: bool = True

class OrganizeRule(BaseModel):
    source_id: int
    destination_root: str
    pattern: str = "{year}/{year}-{month}/{date}_{camera}/{filename}"
    dry_run: bool = True

class TagItem(BaseModel):
    tag: str
    category: Optional[str] = "general"

class FileTagsUpdate(BaseModel):
    file_ids: List[int]
    add_tags: Optional[List[Dict[str, str]]] = []
    remove_tags: Optional[List[Dict[str, str]]] = []
    set_tags: Optional[List[Dict[str, str]]] = None

class FileNotesUpdate(BaseModel):
    file_id: int
    notes: Optional[str] = None
    rating: Optional[int] = None

class BatchTagAction(BaseModel):
    file_ids: List[int]
    action: str = "add" # "add", "remove"
    tags: List[Dict[str, str]] = []

class FaceScanRequest(BaseModel):
    source_id: Optional[int] = None
    folder: Optional[str] = None
    media_type: str = "all" # "all", "photo", "video"
    step_sec: float = 1.5
    force_rescan: bool = False

class PersonRenameRequest(BaseModel):
    name: str
    sync_to_tags: bool = True

class PersonMergeRequest(BaseModel):
    target_person_id: int
    source_person_ids: List[int]

class FaceAssignRequest(BaseModel):
    target_person_id: int

class SemanticSearchRequest(BaseModel):
    query: str
    source_id: Optional[int] = None
    folder: Optional[str] = None
    media_type: str = "all" # "all", "photo", "video", "audio"
    limit: int = 50
    min_score: float = 0.20
    modality: str = "all" # "all", "vision_frame", "audio_track", "text_note"

class SemanticSimilarRequest(BaseModel):
    file_id: int
    source_id: Optional[int] = None
    folder: Optional[str] = None
    limit: int = 50
    min_score: float = 0.40

class ScriptMatchRequest(BaseModel):
    script_text: str
    source_id: Optional[int] = None
    folder: Optional[str] = None
    limit_per_beat: int = 3
    min_score: float = 0.20

class SemanticIndexRequest(BaseModel):
    source_id: Optional[int] = None
    folder: Optional[str] = None
    media_type: str = "all"
    force_rescan: bool = False
    keyframe_step_sec: float = 4.0

