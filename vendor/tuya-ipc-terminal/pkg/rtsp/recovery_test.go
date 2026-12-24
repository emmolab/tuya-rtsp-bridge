package rtsp

import (
	"bufio"
	"errors"
	"io"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/pion/rtp"
	"tuya-ipc-terminal/pkg/core"
	"tuya-ipc-terminal/pkg/storage"
)

func TestPlayResponsePrecedesMediaAndAdvertisesActualSequence(t *testing.T) {
	forwarder := NewRTPForwarder()
	viewer, writer := net.Pipe()
	defer viewer.Close()
	defer writer.Close()
	if err := forwarder.AddTCPClient("session", writer, 0, 2, 4, true, true); err != nil {
		t.Fatal(err)
	}
	packet := &rtp.Packet{Header: rtp.Header{Version: 2, SequenceNumber: 400, Timestamp: 12345, Marker: true}, Payload: []byte{0x65, 1}}
	forwarder.ForwardVideoPacket(packet)
	_ = viewer.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
	if _, err := viewer.Read(make([]byte, 1)); err == nil {
		t.Fatal("media was sent before PLAY")
	}
	_ = viewer.SetReadDeadline(time.Now().Add(time.Second))
	bridge := &WebRTCBridge{rtpForwarder: forwarder}
	client := &RTSPClient{conn: writer, session: "session", videoControlURL: "rtsp://example/camera/video", audioControlURL: "rtsp://example/camera/audio", stream: &CameraStream{webrtcBridge: bridge}}
	request := &RTSPRequest{CSeq: 3, Headers: map[string]string{"Session": "session"}}
	done := make(chan struct{})
	go func() { (&RTSPServer{}).handlePlay(client, request); close(done) }()
	reader := bufio.NewReader(viewer)
	var response strings.Builder
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatal(err)
		}
		response.WriteString(line)
		if line == "\r\n" {
			break
		}
	}
	if !strings.Contains(response.String(), "RTP-Info: url=rtsp://example/camera/video;seq=1,url=rtsp://example/camera/audio;seq=1\r\n") || strings.Contains(response.String(), "rtptime=") {
		t.Fatalf("unexpected PLAY response: %s", response.String())
	}
	<-done
	for _, seq := range []uint16{400, 403} {
		packet.SequenceNumber = seq
		go forwarder.ForwardVideoPacket(packet)
		header := make([]byte, 4)
		if _, err := io.ReadFull(reader, header); err != nil {
			t.Fatal(err)
		}
		data := make([]byte, int(header[2])<<8|int(header[3]))
		if _, err := io.ReadFull(reader, data); err != nil {
			t.Fatal(err)
		}
		var received rtp.Packet
		if err := received.Unmarshal(data); err != nil {
			t.Fatal(err)
		}
		if header[0] != '$' || received.SequenceNumber != seq-399 || received.Timestamp != 12345 || !received.Marker {
			t.Fatalf("unexpected RTP packet: %+v", received.Header)
		}
	}
	audioPacket := &rtp.Packet{Header: rtp.Header{Version: 2, SequenceNumber: 65000, Timestamp: 6789}, Payload: []byte{2}}
	go forwarder.ForwardAudioPacket(audioPacket)
	header := make([]byte, 4)
	if _, err := io.ReadFull(reader, header); err != nil {
		t.Fatal(err)
	}
	data := make([]byte, int(header[2])<<8|int(header[3]))
	if _, err := io.ReadFull(reader, data); err != nil {
		t.Fatal(err)
	}
	var received rtp.Packet
	if err := received.Unmarshal(data); err != nil {
		t.Fatal(err)
	}
	if header[1] != 2 || received.SequenceNumber != 1 || received.Timestamp != 6789 {
		t.Fatalf("unexpected audio packet: %+v", received.Header)
	}
}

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

func TestSDConnectionCompletesWithoutWaitingForTimeout(t *testing.T) {
	bridge := NewWebRTCBridge(&storage.CameraInfo{}, "sd", nil, nil)
	bridge.handleConnected()
	done := make(chan error, 1)
	go func() { done <- bridge.waiter.Wait() }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("connected SD stream remained blocked")
	}
}

func TestHEVCDataChannelVideoResetsStallTimer(t *testing.T) {
	bridge := NewWebRTCBridge(&storage.CameraInfo{}, "hd", nil, nil)
	bridge.rtpForwarder.setStreamSSRC(10, 20)
	bridge.lastVideo.Store(time.Now().Add(-2 * time.Minute).UnixNano())
	packet := &rtp.Packet{Header: rtp.Header{Version: 2, SSRC: 10}, Payload: []byte{1}}
	data, err := packet.Marshal()
	if err != nil {
		t.Fatal(err)
	}
	bridge.forwardDataChannelRTP(data)
	if bridge.videoStalled(time.Now()) {
		t.Fatal("received HEVC video did not reset the stall timer")
	}
}

func TestConcurrentDataChannelVideoAndShutdown(t *testing.T) {
	bridge := NewWebRTCBridge(&storage.CameraInfo{}, "hd", nil, nil)
	bridge.rtpForwarder.setStreamSSRC(10, 20)
	packet := &rtp.Packet{Header: rtp.Header{Version: 2, SSRC: 10}, Payload: []byte{1}}
	data, err := packet.Marshal()
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				bridge.forwardDataChannelRTP(data)
			}
		}()
	}
	bridge.rtpForwarder.Stop()
	wg.Wait()
}

func TestForwardedVideoMatchesAdvertisedPayloadType(t *testing.T) {
	forwarder := NewRTPForwarder()
	viewer, writer := net.Pipe()
	defer viewer.Close()
	defer writer.Close()
	if err := forwarder.AddTCPClient("viewer", writer, 0, 2, 4, true, false); err != nil {
		t.Fatal(err)
	}
	if err := forwarder.StartClient("viewer", func() error { return nil }); err != nil {
		t.Fatal(err)
	}
	packet := &rtp.Packet{Header: rtp.Header{Version: 2, PayloadType: 98,
		SequenceNumber: 42, Timestamp: 90000, SSRC: 10}, Payload: []byte{0x65, 1}}
	done := make(chan struct{})
	go func() { forwarder.ForwardVideoPacket(packet); close(done) }()
	_ = viewer.SetReadDeadline(time.Now().Add(time.Second))
	header := make([]byte, 4)
	if _, err := io.ReadFull(viewer, header); err != nil {
		t.Fatal(err)
	}
	data := make([]byte, int(header[2])<<8|int(header[3]))
	if _, err := io.ReadFull(viewer, data); err != nil {
		t.Fatal(err)
	}
	var received rtp.Packet
	if err := received.Unmarshal(data); err != nil {
		t.Fatal(err)
	}
	if header[0] != '$' || received.PayloadType != 96 || received.SequenceNumber != 1 || received.Timestamp != 90000 {
		t.Fatalf("unexpected forwarded RTP header: %+v", received.Header)
	}
	if packet.PayloadType != 98 {
		t.Fatal("source packet was modified")
	}
	<-done
}

func TestKeyframeRequestsAreThrottledAndStopOnShutdown(t *testing.T) {
	bridge := NewWebRTCBridge(&storage.CameraInfo{}, "hd", nil, nil)
	var count atomic.Int32
	bridge.sendPLI = func(ssrc uint32) error {
		if ssrc != 42 {
			t.Errorf("unexpected SSRC %d", ssrc)
		}
		count.Add(1)
		return nil
	}
	bridge.requestVideoKeyframe()
	if count.Load() != 0 {
		t.Fatal("requested a keyframe without a video track")
	}
	bridge.videoSSRC.Store(42)
	bridge.sendPendingKeyframe() // A viewer can press PLAY before the video track arrives.
	if count.Load() != 1 {
		t.Fatal("pending keyframe request was not sent when the track arrived")
	}
	var wg sync.WaitGroup
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); bridge.requestVideoKeyframe() }()
	}
	wg.Wait()
	if count.Load() != 1 {
		t.Fatalf("expected one keyframe request, got %d", count.Load())
	}
	bridge.Stop()
	bridge.lastPLI.Store(0)
	bridge.requestVideoKeyframe()
	if count.Load() != 1 {
		t.Fatal("requested a keyframe after shutdown")
	}
}
