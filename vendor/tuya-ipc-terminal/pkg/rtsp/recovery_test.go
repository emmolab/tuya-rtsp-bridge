package rtsp

import (
	"errors"
	"net"
	"sync"
	"testing"
	"time"

	"tuya-ipc-terminal/pkg/core"
	"tuya-ipc-terminal/pkg/storage"
)

func init() { core.InitLogger() }

func TestFailedStreamClosesClientsAndAllowsReplacement(t *testing.T) {
	server := NewRTSPServer(0, nil)
	camera := &storage.CameraInfo{DeviceID: "camera", DeviceName: "Test"}
	stream := NewCameraStream(camera, "hd", nil, nil, server)
	stream.active = true
	server.streams[stream.streamId] = stream
	viewer, client := net.Pipe()
	defer viewer.Close()
	stream.clients["viewer"] = &RTSPClient{conn: client}
	stream.failStream(errors.New("camera disconnected"))
	_ = viewer.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := viewer.Read(make([]byte, 1)); err == nil {
		t.Fatal("viewer connection remained open")
	}
	if _, exists := server.streams[stream.streamId]; exists {
		t.Fatal("failed stream remained in server map")
	}
	replacement := NewCameraStream(camera, "hd", nil, nil, server)
	server.streams[stream.streamId] = replacement
	server.removeStream(stream.streamId, stream)
	if server.streams[stream.streamId] != replacement {
		t.Fatal("old stream cleanup removed its replacement")
	}
}

func TestRepeatedFailureCallbacksCloseClientsOnlyOnce(t *testing.T) {
	server := NewRTSPServer(0, nil)
	camera := &storage.CameraInfo{DeviceID: "camera", DeviceName: "Test"}
	stream, err := server.getOrCreateStream(camera, "hd", nil)
	if err != nil {
		t.Fatal(err)
	}
	viewer, client := net.Pipe()
	defer viewer.Close()
	stream.mutex.Lock()
	stream.clients["viewer"] = &RTSPClient{conn: client}
	stream.mutex.Unlock()
	var calls sync.WaitGroup
	for i := 0; i < 5; i++ {
		calls.Add(1)
		go func() { defer calls.Done(); stream.webrtcBridge.handleError(errors.New("disconnected")) }()
	}
	calls.Wait()
	_ = viewer.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := viewer.Read(make([]byte, 1)); err == nil {
		t.Fatal("viewer connection remained open")
	}
}

func TestPartialBridgeIsStoppedAndStallsAreDetected(t *testing.T) {
	bridge := NewWebRTCBridge(&storage.CameraInfo{}, "hd", nil, nil)
	now := time.Now()
	bridge.lastVideo.Store(now.Add(-61 * time.Second).UnixNano())
	if !bridge.videoStalled(now) {
		t.Fatal("stalled video was not detected")
	}
	bridge.lastVideo.Store(now.UnixNano())
	if bridge.videoStalled(now) {
		t.Fatal("recent video marked stalled")
	}
	bridge.Stop()
	if bridge.ctx.Err() == nil {
		t.Fatal("partially started bridge was not canceled")
	}
}
