package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

type indefiniteCacheRepo struct {
	*subscriptionUserSubRepoStub
	revoked bool
}

func (r *indefiniteCacheRepo) GetActiveByUserIDAndGroupID(ctx context.Context, userID, groupID int64) (*UserSubscription, error) {
	if r.revoked {
		return nil, ErrSubscriptionNotFound
	}
	return r.GetByUserIDAndGroupID(ctx, userID, groupID)
}

func (r *indefiniteCacheRepo) Delete(context.Context, int64) error {
	r.revoked = true
	return nil
}

type indefiniteCachePubSub struct {
	BillingCache
	subscribers []func(string)
	publishErr  error
}

func (*indefiniteCachePubSub) InvalidateSubscriptionCache(context.Context, int64, int64) error {
	return nil
}

func (c *indefiniteCachePubSub) SubscribeSubscriptionCacheInvalidation(_ context.Context, handler func(string)) error {
	c.subscribers = append(c.subscribers, handler)
	return nil
}

func (c *indefiniteCachePubSub) PublishSubscriptionCacheInvalidation(_ context.Context, key string) error {
	if c.publishErr != nil {
		return c.publishErr
	}
	for _, handler := range c.subscribers {
		handler(key)
	}
	return nil
}

func TestIndefiniteSubscriptionInvalidationRetryAndRevocation(t *testing.T) {
	ctx := context.Background()
	const id, userID, groupID = int64(10), int64(11), int64(12)
	repo := &indefiniteCacheRepo{subscriptionUserSubRepoStub: newSubscriptionUserSubRepoStub()}
	repo.seed(&UserSubscription{
		ID: id, UserID: userID, GroupID: groupID, Status: SubscriptionStatusActive, ExpiresAt: time.Now().Add(time.Hour),
	})
	shared := &indefiniteCachePubSub{}
	billing := &BillingCacheService{cache: shared}
	cfg := &config.Config{SubscriptionCache: config.SubscriptionCacheConfig{L1Size: 100, L1TTLSeconds: 60}}
	admin := NewSubscriptionService(nil, repo, billing, nil, cfg)
	peer := NewSubscriptionService(nil, repo, billing, nil, cfg)
	t.Cleanup(admin.Stop)
	t.Cleanup(peer.Stop)

	before, err := peer.GetActiveSubscription(ctx, userID, groupID)
	require.NoError(t, err)
	require.False(t, before.NeverExpires)
	peer.subCacheL1.Wait()
	_, ok := peer.subCacheL1.Get(subCacheKey(userID, groupID))
	require.True(t, ok)

	broadcastErr := errors.New("redis publish interrupted")
	shared.publishErr = broadcastErr
	_, err = admin.MakeIndefinite(ctx, id)
	require.ErrorIs(t, err, broadcastErr)
	persisted, err := repo.GetByID(ctx, id)
	require.NoError(t, err)
	require.True(t, persisted.NeverExpires)

	shared.publishErr = nil
	_, err = admin.MakeIndefinite(ctx, id)
	require.NoError(t, err)
	after, err := peer.GetActiveSubscription(ctx, userID, groupID)
	require.NoError(t, err)
	require.True(t, after.NeverExpires)
	peer.subCacheL1.Wait()

	require.NoError(t, admin.RevokeSubscription(ctx, id))
	_, err = peer.GetActiveSubscription(ctx, userID, groupID)
	require.ErrorIs(t, err, ErrSubscriptionNotFound)
}
