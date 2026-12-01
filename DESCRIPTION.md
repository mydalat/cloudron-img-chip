Internal tool that removes visible AI watermarks (MI-GAN inpainting) and AI provenance metadata (C2PA, EXIF/XMP, IPTC)
from images with [remove-ai-watermarks](https://github.com/wiltodelta/remove-ai-watermarks). Results are stored in an S3 bucket;
originals never leave the app's scratch area and are deleted as soon as a job ends.
