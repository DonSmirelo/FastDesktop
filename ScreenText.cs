using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Web.Script.Serialization;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;
using Windows.Storage.Streams;

class ScreenText {
    // Keep distinct labels on the same row separate; positions refer to the supplied image.
    static List<object> Spans(OcrResult result) {
        var spans = new List<object>();
        foreach (var line in result.Lines) {
            double right = 0, height = 0;
            int x = 0, y = 0;
            var label = new StringBuilder();
            foreach (var word in line.Words) {
                var rect = word.BoundingRect;
                if (label.Length > 0 && (rect.X - right > Math.Max(12, height) || label.Length > 160)) {
                    spans.Add(new { x, y, text = label.ToString() });
                    if (spans.Count >= 100) return spans;
                    label.Clear();
                }
                if (label.Length == 0) { x = (int)rect.X; y = (int)rect.Y; }
                else label.Append(' ');
                label.Append(word.Text);
                right = rect.Right; height = rect.Height;
            }
            if (label.Length > 0) spans.Add(new { x, y, text = label.ToString() });
            if (spans.Count >= 100) break;
        }
        return spans;
    }

    static int Main() {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);
        var engine = OcrEngine.TryCreateFromUserProfileLanguages();
        if (engine == null) return 2;
        var json = new JavaScriptSerializer();
        string line;
        while ((line = Console.ReadLine()) != null) {
            try {
                byte[] bytes = Convert.FromBase64String(line);
                using (var stream = new InMemoryRandomAccessStream()) {
                    using (var writer = new DataWriter(stream)) {
                        writer.WriteBytes(bytes);
                        writer.StoreAsync().AsTask().GetAwaiter().GetResult();
                        writer.DetachStream();
                    }
                    stream.Seek(0);
                    var decoder = BitmapDecoder.CreateAsync(stream).AsTask().GetAwaiter().GetResult();
                    if (Math.Max(decoder.PixelWidth, decoder.PixelHeight) > OcrEngine.MaxImageDimension) {
                        Console.WriteLine("{\"error\":\"image_too_large\"}"); continue;
                    }
                    using (var bitmap = decoder.GetSoftwareBitmapAsync(BitmapPixelFormat.Bgra8, BitmapAlphaMode.Ignore).AsTask().GetAwaiter().GetResult()) {
                        var result = engine.RecognizeAsync(bitmap).AsTask().GetAwaiter().GetResult();
                        Console.WriteLine(json.Serialize(new {lines=Spans(result)}));
                    }
                }
            } catch (Exception) { Console.WriteLine("{\"error\":\"recognition_failed\"}"); }
        }
        return 0;
    }
}
