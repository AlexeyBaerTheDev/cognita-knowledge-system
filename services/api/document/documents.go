package document

import (
	"errors"
	"time"
)

var (
	ErrNotFound  = errors.New("not found")
	ErrInvalidID = errors.New("invalid id")

	ErrFileTooLarge        = errors.New("file is too large")
	ErrEmptyFile           = errors.New("file is empty")
	ErrInvalidPDF          = errors.New("file is not a valid PDF")
	ErrUnsupportedFileType = errors.New("only .pdf and .txt files are supported")
)

const (
	SourceTypeText = "text"
	SourceTypeFile = "file"

	JobTypeIngest     = "ingest"
	JobTypeIngestFile = "ingest_file"

	MaxUploadSize int64 = 20 << 20 // 20 MiB
)

type Document struct {
	ID         string    `json:"id"`
	SourceType string    `json:"sourceType"`
	Content    string    `json:"content"`
	Status     string    `json:"status"`
	CreatedAt  time.Time `json:"createdAt"`
	UpdatedAt  time.Time `json:"updatedAt"`
}

type Job struct {
	ID            string     `json:"id"`
	DocumentID    *string    `json:"documentId"`
	JobType       string     `json:"jobType"`
	Status        string     `json:"status"`
	CurrentStep   *string    `json:"currentStep"`
	Progress      int        `json:"progress"`
	ErrorMessage  *string    `json:"errorMessage"`
	Attempts      int        `json:"attempts"`
	MaxAttempts   int        `json:"maxAttempts"`
	NextAttemptAt *time.Time `json:"nextAttemptAt" db:"next_attempt_at"`
	CreatedAt     time.Time  `json:"createdAt"`
	StartedAt     *time.Time `json:"startedAt"`
	FinishedAt    *time.Time `json:"finishedAt"`
}
