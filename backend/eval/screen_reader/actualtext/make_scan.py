import sys,asyncio; sys.path.insert(0,'.')
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, JpegImagePlugin
import pikepdf, pypdfium2
from app.pipeline.ocr import run_ocr
from app.pipeline.tagger import tag_pdf
from app.pipeline.corrected_text import finish_corrections
out=Path(sys.argv[1]); work=Path(sys.argv[2])
font=lambda n: ImageFont.truetype("/System/Library/Fonts/Supplemental/Times New Roman.ttf",n)
im=Image.new("L",(1700,2200),255); d=ImageDraw.Draw(im)
d.text((200,200),"The Harbor Lantern",font=font(72),fill=0)
lines=["Every evening the keeper climbed the narrow stairs","and lit the lamp before the boats came home.","On stormy nights she rang the old bell as well."]
for i,l in enumerate(lines): d.text((200,400+i*60),l,font=font(44),fill=0)
d.text((200,700),"A second paragraph follows, about the island school.",font=font(44),fill=0)
im.save(work/"s.pdf",resolution=200)
async def main():
    await run_ocr(work/"s.pdf",work/"o.pdf",mode="force",rotate_pages=False,deskew=False)
    print(pypdfium2.PdfDocument(work/"o.pdf")[0].get_textpage().get_text_range())
    k=72/200
    box=lambda x0,y0,x1,y1:{"l":x0*k,"r":x1*k,"t":792-y0*k,"b":792-y1*k}
    st={"title":"The Harbor Lantern","plan_decided":True,"elements":[
      {"type":"heading","level":1,"text":"The Harbor Lantern","page":0,"bbox":box(190,190,900,290),"actual_text":"The Harbour Lantern"},
      {"type":"paragraph","text":" ".join(lines),"page":0,"bbox":box(190,390,1300,590),"actual_text":"Each evening the lighthouse keeper climbed the narrow stairs and lit the lamp before the fishing boats came home. On stormy nights she rang the old bell as well."},
      {"type":"paragraph","text":"A second paragraph follows, about the island school.","page":0,"bbox":box(190,690,1300,760)}]}
    r=await tag_pdf(work/"o.pdf",out,st,language="en",original_filename="scan.pdf")
    t=Path(r.output_path); print("tagged",t)
    print(pypdfium2.PdfDocument(t)[0].get_textpage().get_text_range())
    await finish_corrections(r,st); print("--after"); print(pypdfium2.PdfDocument(t)[0].get_textpage().get_text_range()); print(r.text_as_tagged)
asyncio.run(main())
