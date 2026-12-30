import kr.dogfoot.hwp2hwpx.Hwp2Hwpx;
import kr.dogfoot.hwplib.object.HWPFile;
import kr.dogfoot.hwplib.reader.HWPReader;
import kr.dogfoot.hwpxlib.writer.HWPXWriter;

/** hwp 파일 하나를 hwpx 로 바꾸는 명령줄 진입점. 사용법: Main 입력.hwp 출력.hwpx */
public class Main {
    public static void main(String[] args) throws Exception {
        HWPFile source = HWPReader.fromFile(args[0]);
        HWPXWriter.toFilepath(Hwp2Hwpx.toHWPX(source), args[1]);
    }
}
