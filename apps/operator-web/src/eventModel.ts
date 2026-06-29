export type RoadEvent = {
  id: string;
  risk: "높음" | "중간" | "낮음";
  camera: string;
  location: string;
  recommendedAction: string;
  status: "신규" | "확인 중" | "처리 완료";
};

export const roadEvents: RoadEvent[] = [
  { id: "EVT-001", risk: "높음", camera: "강남대로 CCTV-01", location: "강남대로 북단", recommendedAction: "추천 관할 신고", status: "신규" },
  { id: "EVT-002", risk: "중간", camera: "올림픽대로 CCTV-03", location: "올림픽대로 진입부", recommendedAction: "관제사 확인", status: "확인 중" },
];
