//go:build unit

package service

import (
	"context"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func TestRedeemSubscriptionDaysRejectsIndefiniteSubscription(t *testing.T) {
	ctx := context.Background()
	client := newPaymentConfigServiceTestClient(t)
	userID, groupID, otherGroupID := int64(42), int64(7), int64(8)
	subs := newSubscriptionUserSubRepoStub()
	subs.seed(&UserSubscription{UserID: userID, GroupID: groupID, Status: SubscriptionStatusActive, NeverExpires: true})
	groups := &subscriptionGroupRepoStub{group: &Group{Status: StatusActive, SubscriptionType: SubscriptionTypeSubscription}}
	codes := []*RedeemCode{
		{ID: 101, Code: "ADD", Type: RedeemTypeSubscription, Status: StatusUnused, GroupID: &groupID, ValidityDays: 30},
		{ID: 102, Code: "REMOVE", Type: RedeemTypeSubscription, Status: StatusUnused, GroupID: &groupID, ValidityDays: -30},
		{ID: 103, Code: "OTHER", Type: RedeemTypeSubscription, Status: StatusUnused, GroupID: &otherGroupID, ValidityDays: 30},
	}
	redeemRepo := &paymentOrderLifecycleRedeemRepo{codesByCode: make(map[string]*RedeemCode)}
	for _, code := range codes {
		redeemRepo.codesByCode[code.Code] = code
	}
	userRepo := &mockUserRepo{getByIDUser: &User{ID: userID}}
	svc := NewRedeemService(redeemRepo, userRepo, NewSubscriptionService(groups, subs, nil, client, nil), nil, nil, client, nil, nil)

	for _, code := range codes[:2] {
		_, err := svc.Redeem(ctx, userID, code.Code)
		require.ErrorIs(t, err, ErrSubscriptionIndefinite)
		require.Equal(t, StatusUnused, redeemRepo.codesByCode[code.Code].Status)
	}

	redeemed, err := svc.Redeem(ctx, userID, codes[2].Code)
	require.NoError(t, err)
	require.Equal(t, StatusUsed, redeemed.Status)
	otherSub, err := subs.GetByUserIDAndGroupID(ctx, userID, otherGroupID)
	require.NoError(t, err)
	require.False(t, otherSub.NeverExpires)
}

func TestAdminFulfillmentBypassesLimitAndKeepsRedeemAffiliate(t *testing.T) {
	ctx := context.Background()
	client := newPaymentConfigServiceTestClient(t)
	userID := int64(42)
	inviterID := int64(9001)
	code := &RedeemCode{
		ID: 102, Code: "ADMIN-SUCCESS", Type: RedeemTypeBalance, Value: 20, Status: StatusUnused,
	}
	redeemRepo := &paymentFulfillmentRedeemRepo{
		paymentOrderLifecycleRedeemRepo: paymentOrderLifecycleRedeemRepo{
			codesByCode: map[string]*RedeemCode{code.Code: code},
		},
	}
	userRepo := &mockUserRepo{getByIDUser: &User{ID: userID}}
	userRepo.updateBalanceFn = func(context.Context, int64, float64) error { return nil }
	cache := &paymentFulfillmentRedeemCacheStub{count: redeemMaxFailedAttempts}
	affiliateRepo := &paymentFulfillmentAffiliateRepoStub{
		inviteeSummary: &AffiliateSummary{
			UserID: userID, AffCode: "INVITEE", InviterID: &inviterID, CreatedAt: time.Now().Add(-time.Hour),
		},
		inviterSummary: &AffiliateSummary{
			UserID: inviterID, AffCode: "INVITER", CreatedAt: time.Now().Add(-2 * time.Hour),
		},
	}
	settingSvc := NewSettingService(&paymentFulfillmentSettingRepoStub{values: map[string]string{
		SettingKeyAffiliateEnabled:           "true",
		SettingKeyAffiliateRebateRate:        "10",
		SettingKeyAffiliateRebateFreezeHours: "0",
	}}, nil)
	affiliateSvc := NewAffiliateService(affiliateRepo, settingSvc, nil, nil)
	svc := NewRedeemService(redeemRepo, userRepo, nil, cache, nil, client, nil, affiliateSvc)

	result, err := svc.RedeemForAdminFulfillment(ctx, userID, code.Code)

	require.NoError(t, err)
	require.NotNil(t, result)
	require.Zero(t, cache.getCalls)
	require.Zero(t, cache.incrementCalls)
	require.Equal(t, 1, cache.acquireCalls)
	require.Equal(t, 1, cache.releaseCalls)
	require.Len(t, redeemRepo.useCalls, 1)
	require.Len(t, affiliateRepo.accrueCalls, 1)
	require.Equal(t, inviterID, affiliateRepo.accrueCalls[0].inviterID)
	require.Equal(t, userID, affiliateRepo.accrueCalls[0].inviteeUserID)
	require.InDelta(t, 2, affiliateRepo.accrueCalls[0].amount, 1e-8)
	require.Nil(t, affiliateRepo.accrueCalls[0].sourceOrderID)
}
