package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/server/middleware"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/stretchr/testify/require"
)

type channelMonitorV2GroupAuthorizerStub struct {
	groups []service.Group
	err    error
	calls  []int64
}

type channelMonitorV2ConfigRepoStub struct {
	service.ChannelMonitorV2Repository
	config service.ChannelMonitorV2Config
}

func (r *channelMonitorV2ConfigRepoStub) GetConfig(context.Context) (*service.ChannelMonitorV2Config, error) {
	return &r.config, nil
}

func (r *channelMonitorV2ConfigRepoStub) UpdateConfig(_ context.Context, cfg service.ChannelMonitorV2Config, version int) (*service.ChannelMonitorV2Config, error) {
	if version != r.config.Version {
		return nil, service.ErrChannelMonitorV2ConfigConflict
	}
	cfg.Version++
	r.config = cfg
	return &r.config, nil
}

func TestChannelMonitorV2ConfigUpdateVisibleGroups(t *testing.T) {
	tests := []struct {
		name   string
		body   string
		status int
		groups []int64
	}{
		{"legacy", `{"version":4}`, http.StatusOK, []int64{3}},
		{"all", `{"version":4,"visible_group_ids":null}`, http.StatusOK, nil},
		{"none", `{"version":4,"visible_group_ids":[]}`, http.StatusOK, []int64{}},
		{"selected", `{"version":4,"visible_group_ids":[9,7,9]}`, http.StatusOK, []int64{7, 9}},
		{"invalid", `{"version":4,"visible_group_ids":[0]}`, http.StatusBadRequest, []int64{3}},
		{"conflict", `{"version":3,"visible_group_ids":[]}`, http.StatusConflict, []int64{3}},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			repo := &channelMonitorV2ConfigRepoStub{config: service.ChannelMonitorV2Config{Version: 4, VisibleGroupIDs: []int64{3}}}
			h := NewChannelMonitorV2Handler(service.NewChannelMonitorV2Service(repo), nil)
			recorder := httptest.NewRecorder()
			c, _ := gin.CreateTestContext(recorder)
			c.Request = httptest.NewRequest(http.MethodPut, "/admin/channel-monitor-v2/config", strings.NewReader(test.body))
			c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: 42})

			h.UpdateConfig(c)

			require.Equal(t, test.status, recorder.Code, recorder.Body.String())
			require.Equal(t, test.groups, repo.config.VisibleGroupIDs)
			if test.status == http.StatusOK {
				var res struct {
					Data service.ChannelMonitorV2Config
				}
				require.NoError(t, json.Unmarshal(recorder.Body.Bytes(), &res))
				require.Equal(t, test.groups, res.Data.VisibleGroupIDs)
			}
		})
	}
}

type channelMonitorV2StatusRepoStub struct {
	channelMonitorV2ConfigRepoStub
	matrixFilter service.ChannelMonitorV2Filter
}

func (*channelMonitorV2StatusRepoStub) GetDimensions(context.Context, service.ChannelMonitorV2Filter, service.ChannelMonitorV2Config) (*service.ChannelMonitorV2Dimensions, error) {
	return &service.ChannelMonitorV2Dimensions{Groups: []service.ChannelMonitorV2GroupDimension{
		{ID: 3, Name: "Public"}, {ID: 7, Name: "Hidden"},
	}}, nil
}

func (*channelMonitorV2StatusRepoStub) GetSnapshot(_ context.Context, _ service.ChannelMonitorV2Filter, cfg service.ChannelMonitorV2Config, _ bool) (*service.ChannelMonitorV2Snapshot, error) {
	return &service.ChannelMonitorV2Snapshot{Config: cfg}, nil
}

func (r *channelMonitorV2StatusRepoStub) GetMatrix(_ context.Context, filter service.ChannelMonitorV2Filter, _ service.ChannelMonitorV2Config, groupBy service.ChannelMonitorV2GroupBy, _ bool) (*service.ChannelMonitorV2Matrix, error) {
	r.matrixFilter = filter
	result := &service.ChannelMonitorV2Matrix{GroupBy: groupBy, Items: []service.ChannelMonitorV2MatrixRow{}}
	for _, group := range []service.ChannelMonitorV2GroupDimension{{ID: 3, Name: "Public"}, {ID: 7, Name: "Hidden"}} {
		if !filter.RestrictGroups || slices.Contains(filter.AllowedGroupIDs, group.ID) {
			result.Items = append(result.Items, service.ChannelMonitorV2MatrixRow{GroupID: &group.ID, GroupName: group.Name})
		}
	}
	return result, nil
}

func TestChannelMonitorV2UserAndAdminGroupVisibility(t *testing.T) {
	repo := &channelMonitorV2StatusRepoStub{}
	repo.config = service.ChannelMonitorV2Config{
		Enabled: true, GroupIDs: []int64{3, 7, 11}, VisibleGroupIDs: []int64{3, 9, 11},
	}
	h := &ChannelMonitorV2Handler{
		service:       service.NewChannelMonitorV2Service(repo),
		apiKeyService: &channelMonitorV2GroupAuthorizerStub{groups: []service.Group{{ID: 3}, {ID: 7}, {ID: 9}}},
	}
	call := func(handler gin.HandlerFunc, path string, admin bool, status int) json.RawMessage {
		t.Helper()
		recorder := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(recorder)
		c.Request = httptest.NewRequest(http.MethodGet, path, nil)
		c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: 42})
		if admin {
			c.Set(string(middleware.ContextKeyUserRole), service.RoleAdmin)
		}
		handler(c)
		require.Equal(t, status, recorder.Code, recorder.Body.String())
		var res struct{ Data json.RawMessage }
		require.NoError(t, json.Unmarshal(recorder.Body.Bytes(), &res))
		return res.Data
	}

	var dims service.ChannelMonitorV2Dimensions
	require.NoError(t, json.Unmarshal(call(h.Dimensions, "/dimensions", false, http.StatusOK), &dims))
	require.Equal(t, []service.ChannelMonitorV2GroupDimension{{ID: 3, Name: "Public"}}, dims.Groups)
	require.Equal(t, service.ChannelMonitorV2GroupByPlatformModel, dims.DefaultMatrixGroupBy)
	require.NoError(t, json.Unmarshal(call(h.Dimensions, "/dimensions", true, http.StatusOK), &dims))
	require.Len(t, dims.Groups, 2)

	var snapshot service.ChannelMonitorV2Snapshot
	require.NoError(t, json.Unmarshal(call(h.Snapshot, "/snapshot", false, http.StatusOK), &snapshot))
	require.Nil(t, snapshot.Config.VisibleGroupIDs)
	require.Nil(t, snapshot.Config.GroupIDs)

	for _, mode := range []string{"platform_group", "platform_group_model"} {
		var matrix service.ChannelMonitorV2Matrix
		require.NoError(t, json.Unmarshal(call(h.Matrix, "/matrix?group_by="+mode, false, http.StatusOK), &matrix))
		require.Equal(t, []int64{3}, repo.matrixFilter.AllowedGroupIDs)
		require.Len(t, matrix.Items, 1)
		require.Equal(t, "Public", matrix.Items[0].GroupName)
		require.NoError(t, json.Unmarshal(call(h.AdminMatrix, "/matrix?group_by="+mode, true, http.StatusOK), &matrix))
		require.Len(t, matrix.Items, 2)
	}

	for _, id := range []string{"7", "9", "11", "999", "3&group_id=7"} {
		for _, handler := range []gin.HandlerFunc{h.Dimensions, h.Snapshot, h.Matrix, h.Models, h.Errors, h.Users} {
			call(handler, "/status?group_id="+id, false, http.StatusBadRequest)
		}
	}

	repo.config.VisibleGroupIDs = []int64{}
	require.NoError(t, json.Unmarshal(call(h.Dimensions, "/dimensions", false, http.StatusOK), &dims))
	require.Empty(t, dims.Groups)
	var matrix service.ChannelMonitorV2Matrix
	require.NoError(t, json.Unmarshal(call(h.Matrix, "/matrix?group_by=platform_group", false, http.StatusOK), &matrix))
	require.Empty(t, matrix.Items)
	require.True(t, repo.matrixFilter.RestrictGroups)
}

func (s *channelMonitorV2GroupAuthorizerStub) GetAvailableGroups(_ context.Context, userID int64) ([]service.Group, error) {
	s.calls = append(s.calls, userID)
	return s.groups, s.err
}

func TestChannelMonitorV2QueryListSupportsRepeatedAndCommaValues(t *testing.T) {
	c, _ := gin.CreateTestContext(nil)
	c.Request = httptest.NewRequest("GET", "/?platform=openai,grok&platform=anthropic", nil)
	require.Equal(t, []string{"openai", "grok", "anthropic"}, queryList(c, "platform"))
}

func TestChannelMonitorV2GroupByQueryDefaultsAndRejectsInvalid(t *testing.T) {
	groupBy, err := service.ParseChannelMonitorV2GroupBy("")
	require.NoError(t, err)
	require.Equal(t, service.ChannelMonitorV2GroupByPlatformGroup, groupBy)
	_, err = service.ParseChannelMonitorV2GroupBy("invalid")
	require.Error(t, err)
}

func TestChannelMonitorV2MatrixHandlerRejectsInvalidGroupBy(t *testing.T) {
	gin.SetMode(gin.TestMode)
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	c.Request = httptest.NewRequest(http.MethodGet, "/channel-monitor-v2/matrix?group_by=invalid", nil)
	h := NewChannelMonitorV2Handler(service.NewChannelMonitorV2Service(nil), nil)
	h.Matrix(c)
	require.Equal(t, http.StatusBadRequest, recorder.Code)
}

func TestChannelMonitorV2ScopeFilterUsesAvailableGroupsForOrdinaryUser(t *testing.T) {
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	c.Request = httptest.NewRequest(http.MethodGet, "/channel-monitor-v2/snapshot", nil)
	c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: 42})
	authorizer := &channelMonitorV2GroupAuthorizerStub{groups: []service.Group{{ID: 3}, {ID: 7}}}
	h := &ChannelMonitorV2Handler{apiKeyService: authorizer}
	filter := service.ChannelMonitorV2Filter{GroupIDs: []int64{7, 9}}

	require.True(t, h.scopeFilter(c, &filter, false))
	require.True(t, filter.RestrictGroups)
	require.Equal(t, []int64{3, 7}, filter.AllowedGroupIDs)
	require.Equal(t, []int64{42}, authorizer.calls)
}

func TestChannelMonitorV2ScopeFilterPreservesEmptyOrdinaryUserScope(t *testing.T) {
	recorder := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(recorder)
	c.Request = httptest.NewRequest(http.MethodGet, "/channel-monitor-v2/snapshot", nil)
	c.Set(string(middleware.ContextKeyUser), middleware.AuthSubject{UserID: 42})
	h := &ChannelMonitorV2Handler{apiKeyService: &channelMonitorV2GroupAuthorizerStub{}}
	filter := service.ChannelMonitorV2Filter{}

	require.True(t, h.scopeFilter(c, &filter, false))
	require.True(t, filter.RestrictGroups)
	require.Empty(t, filter.AllowedGroupIDs)
}

func TestChannelMonitorV2ScopeFilterLeavesAdminUnrestricted(t *testing.T) {
	authorizer := &channelMonitorV2GroupAuthorizerStub{}
	h := &ChannelMonitorV2Handler{apiKeyService: authorizer}
	filter := service.ChannelMonitorV2Filter{GroupIDs: []int64{9}}

	require.True(t, h.scopeFilter(nil, &filter, true))
	require.False(t, filter.RestrictGroups)
	require.Nil(t, filter.AllowedGroupIDs)
	require.Empty(t, authorizer.calls)
}
