
def test_cloudx_csi_driver_provisioner():
    import services.k8s_engine.app.csi_driver as csi
    pvc_request = {
        "pv_name": "pvc-claim-12345",
        "capacity_bytes": 10737418240, # 10Gi
        "volume_type": "gp2",
        "project_id": "proj-1"
    }
    vol_payload = csi.create_csi_volume_payload(pvc_request)
    assert vol_payload["name"] == "pvc-claim-12345"
    assert vol_payload["size_gb"] == 10
    assert vol_payload["volume_type"] == "gp2"
