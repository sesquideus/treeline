from django.urls import path
from . import views

urlpatterns = [
    path('', views.summit.MountainListView.as_view(), name='mountain-list'),
    path('statistics', views.StatisticsView.as_view(), name='statistics'),

    path('prominence-tree', views.ProminenceForestView.as_view(), name='prominence-tree'),
    path('isolation-tree', views.IsolationForestView.as_view(), name='isolation-tree'),
    path('slope-tree', views.SlopeTreeView.as_view(), name='slope-tree'),
    path('horizon-forest', views.HorizonTreeView.as_view(), name='horizon-forest'),

    path('summits/geo.json', views.summit.GeoJsonView.as_view(), name='summits-geojson'),
    # Popup detail for a viewport; see mountains/views/viewport.py
    path('summits/detail.json', views.summit.DetailJsonView.as_view(), name='summits-detail-json'),

    path('prominence-tree.json', views.summit.tree.ProminenceJsonView.as_view(), name='prominence-tree-json'),

    path('map', views.map, name='map'),
    # The map's summits and cols for one view; see mountains/views/map_features.py
    path('map/features.json', views.map_features.MapFeaturesView.as_view(), name='map-features'),

    path('rivers/geo.json', views.river.GeoJsonView.as_view(), name='rivers-geojson'),
    path('ranges/geo.json', views.range.GeoJsonView.as_view(), name='ranges-geojson'),
    path('cols/geo.json/', views.col.GeoJsonView.as_view(), name='cols-geojson'),
    path('cols/detail.json', views.col.DetailJsonView.as_view(), name='cols-detail-json'),

    path('summit/<int:pk>/', views.MountainDetailView.as_view(), name='summit-detail'),
    path('summit/<int:pk>/geo.json/', views.SummitDetailGeoJSON.as_view(), name='summit-detail-geojson'),
    path('summit/<int:pk>/names/', views.summit.SummitNamesView.as_view(), name='summit-names'),
    path('summit/<int:pk>/prominence-lineage.json',
         views.summit.ProminenceLineageJson.as_view(),
         name='prominence-lineage-json'),
    path('summit/<int:pk>/isolation-lineage.json',
         views.summit.IsolationLineageJson.as_view(),
         name='isolation-lineage-json'),
    path('summit/search.json', views.summit.SummitSearch.as_view(), name='summit-search'),
    path('summit/compare/', views.SummitCompareView.as_view(), name='summit-compare'),
    path('summit/compare/<int:pk1>/<int:pk2>/', views.SummitCompareView.as_view(), name='summit-compare'),
    path('summit/compare/<int:pk1>/<int:pk2>/geo.json',
         views.summit.ComparisonGeoJson.as_view(),
         name='summit-comparison-geojson'),

    path('col/<int:pk>/', views.col.DetailView.as_view(), name='col'),
    path('cols', views.col.ListView.as_view(), name='col-list'),

    path('river-tree', views.river.RiverForestView.as_view(), name='river-tree'),
    path('river/<int:pk>/', views.river.DetailView.as_view(), name='river-detail'),
    path('rivers', views.river.ListView.as_view(), name='river-list'),

    path('range/<int:pk>/', views.range.DetailView.as_view(), name='range-detail'),
    path('ranges', views.range.ListView.as_view(), name='range-list'),

    # A leaf page: points are reached from whatever references them, so there is no
    # list view and no menu entry.
    path('point/<int:pk>/', views.point.DetailView.as_view(), name='point-detail'),

]
