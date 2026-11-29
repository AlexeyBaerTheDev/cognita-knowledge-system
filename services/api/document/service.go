package document

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
)

const queueName = "jobs"

type Service struct {
	repo      *Repository
	rdb       *redis.Client
	uploadDir string
}

func NewService(repo *Repository, rdb *redis.Client, uploadDir string) *Service {
	return &Service{repo: repo, rdb: rdb, uploadDir: uploadDir}
}

func (s *Service) publishJob(ctx context.Context, jobID, docID string) error {
	payload, err := json.Marshal(map[string]string{
		"jobId":      jobID,
		"documentId": docID,
	})
	if err != nil {
		return fmt.Errorf("marshal job: %w", err)
	}
	if err := s.rdb.LPush(ctx, queueName, payload).Err(); err != nil {
		return fmt.Errorf("push job: %w", err)
	}
	return nil
}

// get text, save document, create job, push into redis and return job id and document id
func (s *Service) CreateFromText(ctx context.Context, text string) (string, string, error) {
	docId := uuid.NewString()
	jobId := uuid.NewString()

	if err := s.repo.CreateDocumentWithJob(ctx, docId, jobId, text); err != nil {
		return "", "", err
	}

	if err := s.publishJob(ctx, jobId, docId); err != nil {
		_ = s.repo.DeleteDocument(ctx, docId)
		return "", "", err
	}

	return docId, jobId, nil
}

func (s *Service) CreateFromFile(ctx context.Context, file io.Reader, originalName string) (string, string, error) {
	originalName = filepath.Base(originalName)

	docID := uuid.NewString()
	jobID := uuid.NewString()

	storagePath, mime, _, err := SaveUploadedFile(s.uploadDir, docID, originalName, file)
	if err != nil {
		return "", "", err
	}

	if err := s.repo.CreateFileDocumentWithJob(
		ctx, docID, jobID, originalName, mime, storagePath,
	); err != nil {
		_ = os.Remove(filepath.Join(s.uploadDir, storagePath))
		return "", "", err
	}

	if err := s.publishJob(ctx, jobID, docID); err != nil {
		_ = s.repo.DeleteDocument(ctx, docID)
		_ = os.Remove(filepath.Join(s.uploadDir, storagePath))
		return "", "", err
	}

	return docID, jobID, nil
}

func (s *Service) GetDocument(ctx context.Context, id string) (*Document, error) {
	if _, err := uuid.Parse(id); err != nil {
		return nil, ErrInvalidID
	}

	return s.repo.GetDocument(ctx, id)
}

func (s *Service) GetJob(ctx context.Context, id string) (*Job, error) {
	if _, err := uuid.Parse(id); err != nil {
		return nil, ErrInvalidID
	}

	return s.repo.GetJob(ctx, id)
}
