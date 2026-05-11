from datetime import datetime
from pathlib import Path
from sqlalchemy import create_engine, String, Integer, DateTime, Text, ForeignKey, Boolean, Table, Column
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, Session

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "kanban.db"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(f"sqlite:///{DB_PATH}", echo=False, future=True,
                       connect_args={"check_same_thread": False})


class Base(DeclarativeBase):
    pass


# Join tables ----------

task_mcp_servers = Table(
    "task_mcp_servers",
    Base.metadata,
    Column("task_id", ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True),
    Column("mcp_server_id", ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
)

cron_mcp_servers = Table(
    "cron_mcp_servers",
    Base.metadata,
    Column("cron_job_id", ForeignKey("cron_jobs.id", ondelete="CASCADE"), primary_key=True),
    Column("mcp_server_id", ForeignKey("mcp_servers.id", ondelete="CASCADE"), primary_key=True),
)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="todo")  # todo | in_progress | done | failed
    assignee: Mapped[str] = mapped_column(String(64), default="human")
    created_by: Mapped[str] = mapped_column(String(64), default="human")  # "human" or agent name
    parent_task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Cost & native tools (populated when the agent finishes).
    cost_usd: Mapped[float | None] = mapped_column(nullable=True)
    usage_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON list of native-tool ids selected for this task (e.g. ["WebSearch"]).
    native_tools_json: Mapped[str] = mapped_column(Text, default="[]")
    # Wiki: free-form path-like category ("research/anthropic"). Empty = inbox.
    category: Mapped[str] = mapped_column(String(256), default="")
    # Path to the rendered wiki page, relative to the wiki/ directory. Set on first
    # successful completion; cleared if the task is deleted.
    wiki_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Per-task model override (e.g. claude-code's haiku/sonnet/opus). Empty = agent default.
    model: Mapped[str] = mapped_column(String(64), default="")
    # "task" | "epic". Epics are decomposed by the agent into sub-stories.
    kind: Mapped[str] = mapped_column(String(16), default="task")

    notes: Mapped[list["Note"]] = relationship("Note", back_populates="task",
                                                cascade="all, delete-orphan",
                                                order_by="Note.created_at")
    mcp_servers: Mapped[list["MCPServer"]] = relationship(
        "MCPServer", secondary=task_mcp_servers, lazy="selectin")


class Note(Base):
    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), nullable=False)
    author: Mapped[str] = mapped_column(String(64), default="human")
    body: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    task: Mapped[Task] = relationship("Task", back_populates="notes")


class CronJob(Base):
    __tablename__ = "cron_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    assignee: Mapped[str] = mapped_column(String(64), nullable=False)
    schedule_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # "interval" | "cron"
    schedule_value: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_fired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    native_tools_json: Mapped[str] = mapped_column(Text, default="[]")
    category: Mapped[str] = mapped_column(String(256), default="")
    model: Mapped[str] = mapped_column(String(64), default="")

    mcp_servers: Mapped[list["MCPServer"]] = relationship(
        "MCPServer", secondary=cron_mcp_servers, lazy="selectin")


class MCPServer(Base):
    __tablename__ = "mcp_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    transport: Mapped[str] = mapped_column(String(32), nullable=False)  # "http" | "sse"
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    # Custom headers, stored as JSON object: {"X-API-Key": "..."}.
    headers_json: Mapped[str] = mapped_column(Text, default="{}")
    # OAuth/DCR state. All nullable; populated only when the server requires OAuth.
    oauth_client_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    oauth_client_secret: Mapped[str | None] = mapped_column(String(512), nullable=True)
    oauth_metadata_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # discovered server metadata
    oauth_access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    oauth_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AppSetting(Base):
    """Generic key/value settings, persisted across restarts."""
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


def init_db() -> None:
    Base.metadata.create_all(engine)
    # Lightweight, idempotent ALTER-TABLE migration for SQLite. Each entry:
    # (table, column_name, ddl_for_add_column).
    migrations = [
        ("tasks", "cost_usd", "ALTER TABLE tasks ADD COLUMN cost_usd FLOAT"),
        ("tasks", "usage_json", "ALTER TABLE tasks ADD COLUMN usage_json TEXT"),
        ("tasks", "native_tools_json",
         "ALTER TABLE tasks ADD COLUMN native_tools_json TEXT DEFAULT '[]'"),
        ("cron_jobs", "native_tools_json",
         "ALTER TABLE cron_jobs ADD COLUMN native_tools_json TEXT DEFAULT '[]'"),
        ("tasks", "category", "ALTER TABLE tasks ADD COLUMN category TEXT DEFAULT ''"),
        ("tasks", "wiki_path", "ALTER TABLE tasks ADD COLUMN wiki_path TEXT"),
        ("cron_jobs", "category", "ALTER TABLE cron_jobs ADD COLUMN category TEXT DEFAULT ''"),
        ("tasks", "model", "ALTER TABLE tasks ADD COLUMN model TEXT DEFAULT ''"),
        ("cron_jobs", "model", "ALTER TABLE cron_jobs ADD COLUMN model TEXT DEFAULT ''"),
        ("tasks", "kind", "ALTER TABLE tasks ADD COLUMN kind TEXT DEFAULT 'task'"),
    ]
    with engine.begin() as conn:
        for table, col, ddl in migrations:
            cols = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
            if not any(row[1] == col for row in cols):
                conn.exec_driver_sql(ddl)


def get_session() -> Session:
    return Session(engine, future=True)
