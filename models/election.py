from datetime import datetime
from pydantic import BaseModel, Field


# ── 基礎模型 ──────────────────────────────────────────────────────────────────

class Election(BaseModel):
    election_id: int
    name: str
    type: str
    date: str
    status: str
    description: str | None = None
    theme_id: str | None = None
    # 開票結果非選舉資料庫審定版時的來源（例：2026 開票當晚計票資訊）
    results_source_url: str | None = None
    results_data_time: str | None = None
    results_note: str | None = None


class ElectionDetail(Election):
    """選舉詳情，可包含額外統計欄位"""
    pass


class RecallResult(BaseModel):
    """罷免投票結果（同意/不同意票）"""
    election_id: int
    election_name: str
    date: str
    target_name: str
    target_office: str
    party: str | None = None
    district: str | None = None
    electors: int | None = None
    threshold_votes: int | None = None
    agree_votes: int
    disagree_votes: int
    valid_votes: int | None = None
    invalid_votes: int | None = None
    total_votes: int | None = None
    threshold_met: int
    passed: int
    note: str | None = None
    source_url: str


class ReferendumArea(BaseModel):
    """公投縣市層級結果（中選會原始縣市名，含 2010 前舊縣市）"""
    area_name: str
    votable_population: int | None = None
    vote_ticket: int | None = None
    valid_ticket: int | None = None
    invalid_ticket: int | None = None
    agree_ticket: int | None = None
    disagree_ticket: int | None = None
    turnout_pct: float | None = None
    agree_pct: float | None = None
    agree_to_votable_pct: float | None = None
    area_result: str | None = None


class ReferendumResult(BaseModel):
    """全國性公投結果（通過與否採中選會公告）"""
    ref_id: int
    case_type: str
    case_no: int
    topic: str
    vote_date: str
    passed: int
    votable_population: int | None = None
    vote_ticket: int | None = None
    valid_ticket: int | None = None
    invalid_ticket: int | None = None
    agree_ticket: int | None = None
    disagree_ticket: int | None = None
    turnout_pct: float | None = None
    agree_to_votable_pct: float | None = None
    national_derived: int
    source_url: str
    fetched_at: str
    areas: list[ReferendumArea] = []


class ElectionMilestone(BaseModel):
    """選舉時程里程碑（中選會工作進行程序表）"""
    vote_date: str
    date: str
    date_end: str | None = None
    label: str
    note: str | None = None
    source_url: str


class Party(BaseModel):
    party_id: int
    name: str
    abbreviation: str | None = None
    color_hex: str | None = None


class Candidate(BaseModel):
    candidate_id: int
    name: str
    party_name: str | None = None
    abbreviation: str | None = None
    color_hex: str | None = None
    district: str | None = None
    votes: float | None = None
    elected: int | None = None
    photo_path: str | None = None
    ballot_no: int | None = None
    background: str | None = None
    prev_win_year: str | None = None


class BulletinProfile(BaseModel):
    """選舉公報刊登的候選人資料（原文照抄，來源見 source_url）"""
    ballot_no: int | None = None
    gender: str | None = None
    birth_date_raw: str | None = None
    birthplace: str | None = None
    party_raw: str | None = None
    education: list[str] = []
    career: list[str] = []
    source_url: str
    source_page: int | None = None


class CandidateDetail(Candidate):
    background: str | None = None
    platform: str | None = None
    bulletin: BulletinProfile | None = None


class CandidateSearchResult(BaseModel):
    name: str
    district: str | None = None
    role: str | None = None  # 正/副總統
    date: str
    election_name: str
    election_type: str
    party_name: str | None = None
    votes: float | None = None
    elected: int | None = None


# ── 選舉結果 ──────────────────────────────────────────────────────────────────

class ElectionResult(BaseModel):
    district: str | None = None
    candidate_name: str
    background: str | None = None
    party_name: str | None = None
    color_hex: str | None = None
    votes: int
    elected: int


class NationalTotal(BaseModel):
    candidate_name: str
    party_name: str | None = None
    color_hex: str | None = None
    total_votes: float


# ── 政黨 ──────────────────────────────────────────────────────────────────────

class PartySeat(BaseModel):
    party_name: str
    abbreviation: str | None = None
    color_hex: str | None = None
    level: str
    count: int


class PartyByDate(BaseModel):
    party_name: str | None = None
    color_hex: str | None = None
    election_type: str
    description: str | None = None
    elected_count: int


class PartyListVote(BaseModel):
    party_name: str
    votes: int
    elected: int | None = None


# ── 摘要與統計 ────────────────────────────────────────────────────────────────

class ElectedCount(BaseModel):
    election_id: int
    elected_count: int


class ElectionCycle(BaseModel):
    date: str
    types: str | None = None
    total_elected: int


class District(BaseModel):
    district: str


# ── 政見 ──────────────────────────────────────────────────────────────────────

class Platform(BaseModel):
    seq: int
    content: str
    candidate_id: int | None = None
    candidate_name: str | None = None
    party_name: str | None = None
    color_hex: str | None = None
    source_url: str | None = None
    note: str | None = None
    content_raw: str | None = None
    # 由本政見抽出的量化承諾數；0 = 無可客觀檢驗的承諾
    target_count: int | None = None


class PlatformSource(BaseModel):
    source_type: str
    url: str | None = None
    local_path: str | None = None
    description: str | None = None
    fetched_at: str | None = None


class PlatformImage(BaseModel):
    local_path: str
    url: str | None = None
    description: str | None = None
    ocr_text: str | None = None


class CandidatePlatformStatus(BaseModel):
    """候選人 + 政見狀態（用於政見頁面的清單）"""
    candidate_id: int
    candidate_name: str
    party_name: str | None = None
    color_hex: str | None = None
    district: str | None = None
    background: str | None = None  # 總統選舉用來區分 正總統 / 副總統
    votes: float | None = None
    elected: int | None = None
    photo_path: str | None = None
    platform_count: int = Field(description="文字政見數")
    image_count: int = Field(description="圖片政見張數")
    bulletin_url: str | None = Field(None, description="2026 公報 PDF（有此欄＝候選人有刊登於公報）")
    bulletin_page: int | None = None


# ── 趨勢 ──────────────────────────────────────────────────────────────────────

class PresidentialTrend(BaseModel):
    date: str
    candidate_name: str
    party_name: str | None = None
    votes: float


class PartyListTrend(BaseModel):
    date: str
    party_name: str
    votes: int
    elected: int | None = None


# ── 縣市長歷屆 ────────────────────────────────────────────────────────────────

class MayoralHistory(BaseModel):
    date: str
    district: str | None = None
    candidate_name: str
    party_name: str | None = None
    votes: int
    election_note: str | None = None


class TotalVotes(BaseModel):
    election_id: int
    total_votes: int


class TownshipResult(BaseModel):
    county: str
    township: str
    votes: int
    candidate_name: str
    background: str | None = None
    party_name: str | None = None
    color_hex: str | None = None
